from __future__ import annotations

import logging
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.compaction.model import CompactionConfig
from runtime.app.compaction.repository import InMemoryProjectionRepository
from runtime.app.compaction.settings import (
    HttpCompactionSettingsClient,
    UserCompactionSettings,
)
from runtime.app.context import ContextBudget
from runtime.app.graph import ReActGraph
from runtime.app.skills.catalog import ToolCatalog
from sextans.common import InternalToken
from testsupport.compaction_fakes import ScriptedCompactionModel


class FakeClock:
    """Controllable monotonic clock for the settings cache TTL."""

    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class SettingsServer:
    """Mock control-plane internal API answering one user's compaction setting."""

    def __init__(self) -> None:
        self.settings_by_user: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.fail: Exception | None = None
        self.status_code = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        if self.status_code != 200:
            return httpx.Response(self.status_code, json={"error": "boom"})
        user_id = request.url.path.split("/")[-2]
        overrides = self.settings_by_user.get(user_id, {})
        return httpx.Response(
            200,
            json={
                "compaction_settings": {
                    "trigger_fraction": 0.70,
                    "tail_fraction": 0.20,
                    "default_trigger_fraction": 0.70,
                    "default_tail_fraction": 0.20,
                    "output_reserve_tokens": 8000,
                    "input_budget_tokens": 24000,
                    "context_window_tokens": 32000,
                    "updated_at": None,
                    **overrides,
                }
            },
        )

    def set(self, user_id: str, **settings: Any) -> None:
        self.settings_by_user[user_id] = settings


class TestHttpCompactionSettingsClient:
    async def test_reads_user_setting_over_internal_api_with_runtime_scope(self) -> None:
        server = SettingsServer()
        tenant_id = str(uuid4())
        user_id = str(uuid4())
        server.set(user_id, trigger_fraction=0.55, tail_fraction=0.15)
        client = HttpCompactionSettingsClient(
            "http://control-plane.test",
            "shared-internal-secret",
            transport=httpx.MockTransport(server.handler),
        )

        settings = await client.settings_for(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=str(uuid4()),
            request_id="req-settings-1",
        )

        assert settings.trigger_fraction == 0.55
        assert settings.tail_fraction == 0.15
        assert len(server.requests) == 1
        request = server.requests[0]
        assert request.method == "GET"
        assert request.url.path == f"/internal/users/{user_id}/compaction-settings"
        token = request.headers["Authorization"].removeprefix("Bearer ")
        claims = InternalToken.verify(
            token,
            secret="shared-internal-secret",
            required_scope="runtime:compaction-settings",
        )
        assert claims["user_id"] == user_id
        assert claims["tenant_id"] == tenant_id

    async def test_caches_setting_for_a_short_ttl_per_user_and_refreshes_after_expiry(
        self,
    ) -> None:
        server = SettingsServer()
        clock = FakeClock()
        tenant_id = str(uuid4())
        first_user = str(uuid4())
        second_user = str(uuid4())
        server.set(first_user, trigger_fraction=0.55, tail_fraction=0.15)
        server.set(second_user, trigger_fraction=0.85, tail_fraction=0.35)
        client = self.make_client(server, clock=clock, ttl_seconds=5.0)

        first = await client.settings_for(
            tenant_id=tenant_id,
            user_id=first_user,
            session_id=str(uuid4()),
            request_id="req-1",
        )
        second = await client.settings_for(
            tenant_id=tenant_id,
            user_id=second_user,
            session_id=str(uuid4()),
            request_id="req-2",
        )
        assert (first.trigger_fraction, first.tail_fraction) == (0.55, 0.15)
        assert (second.trigger_fraction, second.tail_fraction) == (0.85, 0.35)
        assert len(server.requests) == 2

        server.set(first_user, trigger_fraction=0.65, tail_fraction=0.25)
        clock.advance(4.9)
        cached = await client.settings_for(
            tenant_id=tenant_id,
            user_id=first_user,
            session_id=str(uuid4()),
            request_id="req-3",
        )
        assert (cached.trigger_fraction, cached.tail_fraction) == (0.55, 0.15)
        assert len(server.requests) == 2

        clock.advance(0.2)
        refreshed = await client.settings_for(
            tenant_id=tenant_id,
            user_id=first_user,
            session_id=str(uuid4()),
            request_id="req-4",
        )
        assert (refreshed.trigger_fraction, refreshed.tail_fraction) == (0.65, 0.25)
        assert len(server.requests) == 3

    async def test_transport_failure_falls_back_to_defaults_and_warns_without_caching(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = SettingsServer()
        clock = FakeClock()
        server.fail = httpx.ConnectError("control plane unavailable")
        client = self.make_client(server, clock=clock)
        request = {
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "session_id": str(uuid4()),
            "request_id": "req-fail",
        }

        with caplog.at_level(logging.WARNING):
            settings = await client.settings_for(**request)

        assert settings == UserCompactionSettings.default()
        assert (settings.trigger_fraction, settings.tail_fraction) == (0.70, 0.20)
        assert self.warnings(caplog)

        server.fail = None
        server.set(request["user_id"], trigger_fraction=0.50, tail_fraction=0.10)
        recovered = await client.settings_for(**request)
        assert (recovered.trigger_fraction, recovered.tail_fraction) == (0.50, 0.10)
        assert len(server.requests) == 2

    @pytest.mark.parametrize(
        "overrides",
        [
            {"trigger_fraction": 0.50, "tail_fraction": 0.60},
            {"trigger_fraction": 0.0, "tail_fraction": 0.20},
            {"trigger_fraction": "fast", "tail_fraction": 0.20},
            {"trigger_fraction": 0.70, "tail_fraction": None},
        ],
    )
    async def test_invalid_payload_falls_back_to_defaults_and_warns(
        self, overrides: dict[str, Any], caplog: pytest.LogCaptureFixture
    ) -> None:
        server = SettingsServer()
        user_id = str(uuid4())
        server.set(user_id, **overrides)
        client = self.make_client(server, clock=FakeClock())

        with caplog.at_level(logging.WARNING):
            settings = await client.settings_for(
                tenant_id=str(uuid4()),
                user_id=user_id,
                session_id=str(uuid4()),
                request_id="req-invalid",
            )

        assert (settings.trigger_fraction, settings.tail_fraction) == (0.70, 0.20)
        assert self.warnings(caplog)

    async def test_http_error_status_falls_back_to_defaults_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = SettingsServer()
        server.status_code = 503
        client = self.make_client(server, clock=FakeClock())

        with caplog.at_level(logging.WARNING):
            settings = await client.settings_for(
                tenant_id=str(uuid4()),
                user_id=str(uuid4()),
                session_id=str(uuid4()),
                request_id="req-http-error",
            )

        assert (settings.trigger_fraction, settings.tail_fraction) == (0.70, 0.20)
        assert self.warnings(caplog)

    @staticmethod
    def make_client(
        server: SettingsServer, *, clock: FakeClock, ttl_seconds: float = 5.0
    ) -> HttpCompactionSettingsClient:
        return HttpCompactionSettingsClient(
            "http://control-plane.test",
            "shared-internal-secret",
            transport=httpx.MockTransport(server.handler),
            ttl_seconds=ttl_seconds,
            clock=clock,
        )

    @staticmethod
    def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.levelno >= logging.WARNING
            and "compaction settings" in record.getMessage()
        ]


class FaultProjectionRepository:
    """In-memory projection repository with switchable save_candidate failures."""

    def __init__(self) -> None:
        self.inner = InMemoryProjectionRepository()
        self.fail_save_candidate = False

    async def save_candidate(self, projection, slots):
        if self.fail_save_candidate:
            raise ConnectionError("injected save_candidate failure")
        return await self.inner.save_candidate(projection, slots)

    async def get_projection(self, projection_id):
        return await self.inner.get_projection(projection_id)

    async def get_active(self, thread_id):
        return await self.inner.get_active(thread_id)

    async def activate(self, thread_id, projection_id) -> None:
        await self.inner.activate(thread_id, projection_id)

    async def restore_previous_active(self, thread_id, projection_id, previous) -> None:
        await self.inner.restore_previous_active(thread_id, projection_id, previous)

    async def list_projections(self, thread_id):
        return await self.inner.list_projections(thread_id)

    async def slots_for(self, projection_id):
        return await self.inner.slots_for(projection_id)

    async def load_circuit(self, thread_id):
        return await self.inner.load_circuit(thread_id)

    async def save_circuit(self, circuit) -> None:
        await self.inner.save_circuit(circuit)


class UserSettingsRuntimeHarness:
    """Runs the real runtime model-call compaction path against a mocked settings API."""

    def __init__(
        self,
        *,
        max_tokens: int = 4000,
        tool_output_max_chars: int = 12000,
        ttl_seconds: float = 5.0,
        clock: FakeClock | None = None,
        compaction_config: CompactionConfig | None = None,
        repository: Any | None = None,
    ) -> None:
        self.budget = ContextBudget(
            max_tokens=max_tokens, tool_output_max_chars=tool_output_max_chars
        )
        self.archive = InMemoryArchiveRecorder()
        self.repo = repository if repository is not None else InMemoryProjectionRepository()
        self.model = ScriptedCompactionModel()
        self.server = SettingsServer()
        self.clock = clock or FakeClock()
        self.settings_client = HttpCompactionSettingsClient(
            "http://control-plane.test",
            "shared-internal-secret",
            transport=httpx.MockTransport(self.server.handler),
            ttl_seconds=ttl_seconds,
            clock=self.clock,
        )
        graph = ReActGraph(
            self.model,
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=self.budget,
            archive=self.archive,
            compaction_config=compaction_config or CompactionConfig(),
            projection_repository=self.repo,
            compaction_settings=self.settings_client,
        )
        self.compiled = graph.compile()

    @staticmethod
    def state(
        session_id: UUID,
        messages: list[BaseMessage],
        *,
        tenant_id: str,
        user_id: str,
    ) -> dict[str, Any]:
        return {
            "messages": messages,
            "session_id": str(session_id),
            "tenant_id": tenant_id,
            "user_id": user_id,
            "run_id": "run-user-settings",
            "request_id": "req-user-settings",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "active_skills": [],
            "available_skills": [],
        }

    @staticmethod
    def history(
        prefix_chars: int = 20, filler_count: int = 12, filler_chars: int = 120
    ) -> list[BaseMessage]:
        messages: list[BaseMessage] = [
            HumanMessage(
                content="初始任务约束：只能使用水系溶剂，实验温度不得超过 60 度。"
                + "开" * prefix_chars,
                id="msg-opening",
            )
        ]
        for index in range(filler_count):
            messages.append(
                HumanMessage(
                    content=f"第{index}轮补充：历史讨论细节" + f"资{index}" * filler_chars,
                    id=f"msg-old-{index}",
                )
            )
            messages.append(
                AIMessage(
                    content=f"第{index}轮回答：旧结论摘要" + "答" * (filler_chars // 2),
                    id=f"ai-old-{index}",
                )
            )
        messages.append(HumanMessage(content="最新问题：当前浓度是多少？", id="msg-latest"))
        return messages

    async def run_call(
        self,
        session_id: UUID,
        messages: list[BaseMessage],
        *,
        tenant_id: str,
        user_id: str,
    ) -> None:
        await self.compiled.ainvoke(
            self.state(session_id, messages, tenant_id=tenant_id, user_id=user_id),
            config={"configurable": {"thread_id": str(session_id)}},
        )

    @staticmethod
    def derived_messages(messages: list[Any]) -> list[Any]:
        return [
            message
            for message in messages
            if message.additional_kwargs.get("derived_context") is True
        ]

    @classmethod
    def tail_after_projection(cls, messages: list[Any]) -> list[Any]:
        for index, message in enumerate(messages):
            if message.additional_kwargs.get("derived_context") is True:
                return list(messages[index + 1 :])
        return []

    def tail_tokens(self, messages: list[Any]) -> int:
        return sum(self.budget.estimate_message(message) for message in messages)


class TestPerUserCompactionSettingsOnModelCall:
    async def test_two_users_on_one_runtime_honour_their_own_trigger_threshold(self) -> None:
        harness = UserSettingsRuntimeHarness(max_tokens=8000)
        history = harness.history()
        tenant_id = str(uuid4())
        low_user = str(uuid4())
        high_user = str(uuid4())
        harness.server.set(low_user, trigger_fraction=0.40, tail_fraction=0.20)
        harness.server.set(high_user, trigger_fraction=0.95, tail_fraction=0.20)

        low_session = uuid4()
        high_session = uuid4()
        await harness.run_call(low_session, history, tenant_id=tenant_id, user_id=low_user)
        await harness.run_call(high_session, history, tenant_id=tenant_id, user_id=high_user)

        assert await harness.repo.get_active(str(low_session)) is not None
        assert await harness.repo.get_active(str(high_session)) is None
        low_compacted = [
            record
            for record in await harness.archive.list_records(low_session)
            if record.kind == "context.compacted"
        ]
        high_compacted = [
            record
            for record in await harness.archive.list_records(high_session)
            if record.kind == "context.compacted"
        ]
        assert len(low_compacted) == 1
        assert not high_compacted
        assert harness.derived_messages(harness.model.seen[0])
        assert not harness.derived_messages(harness.model.seen[1])
        requested_users = {
            request.url.path.split("/")[-2] for request in harness.server.requests
        }
        assert requested_users == {low_user, high_user}

    async def test_tail_fraction_controls_the_verbatim_tail_per_user(self) -> None:
        harness = UserSettingsRuntimeHarness(max_tokens=8000)
        history = harness.history()
        tenant_id = str(uuid4())
        narrow_user = str(uuid4())
        wide_user = str(uuid4())
        harness.server.set(narrow_user, trigger_fraction=0.40, tail_fraction=0.05)
        harness.server.set(wide_user, trigger_fraction=0.40, tail_fraction=0.15)

        narrow_session = uuid4()
        wide_session = uuid4()
        await harness.run_call(
            narrow_session, history, tenant_id=tenant_id, user_id=narrow_user
        )
        await harness.run_call(
            wide_session, history, tenant_id=tenant_id, user_id=wide_user
        )

        narrow_tail = harness.tail_after_projection(harness.model.seen[0])
        wide_tail = harness.tail_after_projection(harness.model.seen[1])
        assert 0 < harness.tail_tokens(narrow_tail) <= 0.05 * 8000
        assert 0 < harness.tail_tokens(wide_tail) <= 0.15 * 8000
        assert len(wide_tail) > len(narrow_tail)
        narrow_active = await harness.repo.get_active(str(narrow_session))
        wide_active = await harness.repo.get_active(str(wide_session))
        assert narrow_active is not None and wide_active is not None
        assert narrow_active.tail_start_message_id == narrow_tail[0].id
        assert wide_active.tail_start_message_id == wide_tail[0].id
        assert narrow_tail[-1].content == "最新问题：当前浓度是多少？"

    async def test_settings_read_failure_falls_back_to_default_70_20_and_completes_call(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        harness = UserSettingsRuntimeHarness(
            max_tokens=4000,
            compaction_config=CompactionConfig(
                trigger_fraction=0.95, tail_fraction=0.40
            ),
        )
        harness.server.fail = httpx.ConnectError("control plane unavailable")
        session_id = uuid4()
        user_id = str(uuid4())

        with caplog.at_level(logging.WARNING):
            await harness.run_call(
                session_id,
                harness.history(),
                tenant_id=str(uuid4()),
                user_id=user_id,
            )

        active = await harness.repo.get_active(str(session_id))
        assert active is not None
        records = await harness.archive.list_records(session_id)
        assert [r.kind for r in records].count("context.compacted") == 1
        assert any(r.kind == "model.response" for r in records)
        assert len(harness.model.seen) == 1
        tail_tokens = harness.tail_tokens(
            harness.tail_after_projection(harness.model.seen[0])
        )
        assert 0 < tail_tokens <= 0.20 * 4000
        assert self.read_warning(caplog)

    async def test_invalid_setting_combination_falls_back_to_defaults_and_completes_call(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        harness = UserSettingsRuntimeHarness(
            max_tokens=4000,
            compaction_config=CompactionConfig(
                trigger_fraction=0.95, tail_fraction=0.40
            ),
        )
        session_id = uuid4()
        user_id = str(uuid4())
        harness.server.set(user_id, trigger_fraction=0.50, tail_fraction=0.60)

        with caplog.at_level(logging.WARNING):
            await harness.run_call(
                session_id,
                harness.history(),
                tenant_id=str(uuid4()),
                user_id=user_id,
            )

        active = await harness.repo.get_active(str(session_id))
        assert active is not None
        tail_tokens = harness.tail_tokens(
            harness.tail_after_projection(harness.model.seen[0])
        )
        assert 0 < tail_tokens <= 0.20 * 4000
        assert self.read_warning(caplog)

    async def test_setting_change_applies_to_next_model_call_without_rebuilding_projection(
        self,
    ) -> None:
        harness = UserSettingsRuntimeHarness(max_tokens=8000)
        history = harness.history()
        tenant_id = str(uuid4())
        user_id = str(uuid4())
        session_id = uuid4()
        thread_id = str(session_id)
        harness.server.set(user_id, trigger_fraction=0.95, tail_fraction=0.20)

        await harness.run_call(
            session_id, history, tenant_id=tenant_id, user_id=user_id
        )
        assert await harness.repo.get_active(thread_id) is None
        assert not harness.derived_messages(harness.model.seen[0])

        harness.server.set(user_id, trigger_fraction=0.40, tail_fraction=0.20)
        harness.clock.advance(6.0)
        follow_up = HumanMessage(content="短追问", id="msg-follow-1")
        await harness.run_call(
            session_id,
            [*history, follow_up],
            tenant_id=tenant_id,
            user_id=user_id,
        )
        first_active = await harness.repo.get_active(thread_id)
        assert first_active is not None
        assert harness.derived_messages(harness.model.seen[1])

        harness.server.set(user_id, trigger_fraction=0.95, tail_fraction=0.05)
        harness.clock.advance(6.0)
        await harness.run_call(
            session_id,
            [*history, follow_up, HumanMessage(content="再追问", id="msg-follow-2")],
            tenant_id=tenant_id,
            user_id=user_id,
        )

        still_active = await harness.repo.get_active(thread_id)
        assert still_active is not None
        assert still_active.projection_id == first_active.projection_id
        assert still_active.content_hash == first_active.content_hash
        records = await harness.archive.list_records(session_id)
        assert [r.kind for r in records].count("context.compacted") == 1
        view = harness.derived_messages(harness.model.seen[2])
        assert len(view) == 1
        assert view[0].content == first_active.to_message().content
        tail = harness.tail_after_projection(harness.model.seen[2])
        assert tail[0].id == first_active.tail_start_message_id
        requested_users = {
            request.url.path.split("/")[-2] for request in harness.server.requests
        }
        assert requested_users == {user_id}
        assert len(harness.server.requests) == 3

    async def test_tail_fraction_change_applies_to_the_next_compaction(self) -> None:
        harness = UserSettingsRuntimeHarness(max_tokens=8000)
        history = harness.history()
        tenant_id = str(uuid4())
        user_id = str(uuid4())
        session_id = uuid4()
        thread_id = str(session_id)
        harness.server.set(user_id, trigger_fraction=0.30, tail_fraction=0.20)

        await harness.run_call(
            session_id, history, tenant_id=tenant_id, user_id=user_id
        )
        first_active = await harness.repo.get_active(thread_id)
        assert first_active is not None

        harness.server.set(user_id, trigger_fraction=0.30, tail_fraction=0.05)
        harness.clock.advance(6.0)
        await harness.run_call(
            session_id,
            [*history, HumanMessage(content="追加问题", id="msg-follow-tail")],
            tenant_id=tenant_id,
            user_id=user_id,
        )

        second_active = await harness.repo.get_active(thread_id)
        assert second_active is not None
        assert second_active.projection_id != first_active.projection_id
        tail_tokens = harness.tail_tokens(
            harness.tail_after_projection(harness.model.seen[1])
        )
        assert 0 < tail_tokens <= 0.05 * 8000

    async def test_changing_setting_does_not_reset_open_compaction_circuit(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        repo = FaultProjectionRepository()
        repo.fail_save_candidate = True
        harness = UserSettingsRuntimeHarness(max_tokens=8000, repository=repo)
        tenant_id = str(uuid4())
        user_id = str(uuid4())
        session_id = uuid4()
        thread_id = str(session_id)
        harness.server.set(user_id, trigger_fraction=0.40, tail_fraction=0.20)
        config = {"configurable": {"thread_id": thread_id}}
        await harness.compiled.aupdate_state(
            config,
            harness.state(
                session_id,
                harness.history(),
                tenant_id=tenant_id,
                user_id=user_id,
            ),
            as_node="__start__",
        )

        for _ in range(3):
            await harness.compiled.ainvoke({}, config=config)
        opened = await repo.load_circuit(thread_id)
        assert opened is not None
        assert opened.circuit_open is True
        assert opened.consecutive_failures == 3
        failures_before = [
            record
            for record in await harness.archive.list_records(session_id)
            if record.kind == "context.compaction.failed"
        ]
        assert len(failures_before) == 3

        harness.server.set(user_id, trigger_fraction=0.30, tail_fraction=0.10)
        harness.clock.advance(6.0)
        with caplog.at_level(logging.WARNING):
            await harness.compiled.ainvoke({}, config=config)

        after = await repo.load_circuit(thread_id)
        assert after is not None
        assert after.circuit_open is True
        assert after.consecutive_failures == 3
        assert after.failure_attempts == opened.failure_attempts
        records_after = await harness.archive.list_records(session_id)
        assert len(
            [r for r in records_after if r.kind == "context.compaction.failed"]
        ) == 3
        assert await repo.get_active(thread_id) is None
        assert len(harness.model.seen) == 4
        assert {
            request.url.path.split("/")[-2] for request in harness.server.requests
        } == {user_id}
        assert len(harness.server.requests) == 2

    @staticmethod
    def read_warning(caplog: pytest.LogCaptureFixture) -> bool:
        return any(
            record.levelno >= logging.WARNING
            and "compaction settings" in record.getMessage()
            and "0.70/0.20" in record.getMessage()
            for record in caplog.records
        )
