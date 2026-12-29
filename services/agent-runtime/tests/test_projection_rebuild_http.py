from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import httpx
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.memory import InMemoryArchiveRecorder
from runtime.app.compaction.model import CompactionConfig, RebuildRequest
from runtime.app.compaction.rebuild import ProjectionRebuilder
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import (
    InMemoryProjectionRepository,
    RecorderArchiveSequenceLookup,
    TrajectoryContentReader,
)
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.main import RuntimeApplication
from runtime.app.projection_api import RebuildProjectionHttpRequest
from sextans.common import InternalToken


class HttpRebuildScenario:
    def __init__(
        self,
        secret: str = "injected-http-rebuild-secret-0123456789ab",
        *,
        session_id: UUID | None = None,
        tenant_id: UUID | None = None,
    ) -> None:
        self.secret = secret
        self.archive = InMemoryArchiveRecorder()
        self.budget = ContextBudget(max_tokens=2400, tool_output_max_chars=12000)
        self.repo = InMemoryProjectionRepository()
        self.session_id = session_id or uuid4()
        self.thread_id = str(self.session_id)
        self.tenant_id = tenant_id or uuid4()
        self.realtime = None
        self.last_view = None

    async def prepare(self) -> None:
        capture = ArchiveCapture(self.archive)
        compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.55, tail_fraction=0.20),
            repository=self.repo,
            sequence_lookup=RecorderArchiveSequenceLookup(self.archive),
            trajectory=capture,
            context_budget=self.budget,
            content_reader=TrajectoryContentReader(capture),
            algorithm_registry=AlgorithmRegistry.default(self.budget),
        )
        messages: list[AnyMessage] = [
            HumanMessage(
                content="研发目标：涂层评估。约束：温度不得超过 80 度，不得使用溶剂 S1。",
                id="h-u1",
            ),
            AIMessage(content="确认采用 A 工艺。", id="h-a1"),
            ToolMessage(
                content="硬度测试 6H，附着力 9.2 MPa，膜厚 85 μm。" + "记录" * 450,
                tool_call_id="h-tc1",
                id="h-t1",
            ),
            HumanMessage(
                content="补充约束：固化湿度不得超过 50%。" * 8,
                id="h-u2",
            ),
            HumanMessage(
                content="请继续评估批次差异并给出下一步建议。" * 20,
                id="h-u-tail",
            ),
        ]
        state: dict[str, Any] = {
            "messages": messages,
            "session_id": str(self.session_id),
            "tenant_id": str(self.tenant_id),
            "user_id": str(uuid4()),
            "run_id": "run-http-rebuild",
            "request_id": "req-http-rebuild",
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        view = await compactor.view_for(state, "系统提示", [], thread_id=self.thread_id)
        assert view is not None and view.compacted_now is True
        self.realtime = view.projection
        self.last_view = view

    def settings(self) -> Settings:
        return Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": self.secret,
                "ALLOW_DEV_DEFAULTS": "true",
                "LLM_PROVIDER": "scripted",
            }
        )

    def token(
        self,
        *,
        scope: str = "runtime:projection_rebuild",
        tenant_id: str | None = None,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
    ) -> str:
        return InternalToken.issue(
            secret=self.secret,
            tenant_id=tenant_id or str(self.tenant_id),
            user_id=str(uuid4()),
            request_id=f"req-{uuid4()}",
            scope=scope,
            actor_kind=actor_kind,
            actor_id=actor_id,
        )

    def payload(self, **overrides: Any) -> dict[str, Any]:
        assert self.realtime is not None
        data: dict[str, Any] = {
            "tenant_id": str(self.tenant_id),
            "thread_id": self.thread_id,
            "from_seq": self.realtime.from_seq,
            "to_seq": self.realtime.to_seq,
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "algorithm_version": "context-projection-v2",
        }
        data.update(overrides)
        return data


class TestProjectionRebuildHttpEndpoint:
    async def test_scenario_fixture_keeps_schema_budget_headroom_across_ids(self) -> None:
        # UUID hex letters/digits shift the token estimate of embedded record ids;
        # fixed adversarial ids plus a spread of ids must all compact well inside
        # the schema-inclusive input budget without squeezing the system prompt.
        for index in range(1, 25):
            scenario = HttpRebuildScenario(
                session_id=UUID(int=index),
                tenant_id=UUID(int=1_000_000 + index),
            )
            await scenario.prepare()
            view = scenario.last_view
            assert view is not None and view.system_prompt == "系统提示"
            assert scenario.realtime is not None
            view_tokens = scenario.budget.estimate_prompt_tokens(
                view.system_prompt, [], view.messages
            )
            assert view_tokens < scenario.budget.input_budget_tokens

    async def test_internal_rebuild_endpoint_auth_idempotency_and_defaults(self) -> None:
        scenario = HttpRebuildScenario()
        await scenario.prepare()
        runtime = RuntimeApplication(settings=scenario.settings())
        target_repo = InMemoryProjectionRepository()
        runtime.projection_rebuilder = ProjectionRebuilder(
            repository=target_repo,
            archive=scenario.archive,
            registry=AlgorithmRegistry.default(scenario.budget),
        )
        url = f"/internal/sessions/{scenario.session_id}/projections/rebuild"
        transport = httpx.ASGITransport(app=runtime.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://runtime"
        ) as client:
            unauth = await client.post(url, json=scenario.payload())
            assert unauth.status_code == 401

            wrong_scope = await client.post(
                url,
                json=scenario.payload(),
                headers={
                    "Authorization": f"Bearer {scenario.token(scope='runtime:run')}"
                },
            )
            assert wrong_scope.status_code == 401

            wrong_tenant = await client.post(
                url,
                json=scenario.payload(),
                headers={
                    "Authorization": f"Bearer {scenario.token(tenant_id=str(uuid4()))}"
                },
            )
            assert wrong_tenant.status_code == 403

            bad_version = await client.post(
                url,
                json=scenario.payload(algorithm_version="nope-v99"),
                headers={"Authorization": f"Bearer {scenario.token()}"},
            )
            assert bad_version.status_code == 400

            bad_range = await client.post(
                url,
                json=scenario.payload(from_seq=50, to_seq=10),
                headers={"Authorization": f"Bearer {scenario.token()}"},
            )
            assert bad_range.status_code == 400

            ok_headers = {"Authorization": f"Bearer {scenario.token()}"}
            first = await client.post(
                url, json=scenario.payload(), headers=ok_headers
            )
            assert first.status_code == 200
            body1 = first.json()
            assert body1["projection_id"] == str(scenario.realtime.projection_id)
            assert body1["content_hash"] == scenario.realtime.content_hash
            assert body1["algorithm_version"] == "context-projection-v2"
            assert body1["activated"] is False
            assert body1["inserted"] is True
            assert await target_repo.get_active(scenario.thread_id) is None

            second = await client.post(
                url, json=scenario.payload(), headers=ok_headers
            )
            assert second.status_code == 200
            assert second.json()["inserted"] is False
            assert second.json()["projection_id"] == body1["projection_id"]

            activated = await client.post(
                url,
                json=scenario.payload(activate=True),
                headers=ok_headers,
            )
            assert activated.status_code == 200
            assert activated.json()["activated"] is True
            assert await target_repo.get_active(scenario.thread_id) is not None

        empty_runtime = RuntimeApplication(settings=scenario.settings())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=empty_runtime.app),
            base_url="http://runtime",
        ) as client:
            not_ready = await client.post(
                url,
                json=scenario.payload(),
                headers={"Authorization": f"Bearer {scenario.token()}"},
            )
            assert not_ready.status_code == 503

    def test_http_request_dto_maps_to_domain_rebuild_request(self) -> None:
        request = RebuildProjectionHttpRequest(
            tenant_id=uuid4(),
            thread_id="thread-x",
            from_seq=2,
            to_seq=9,
            algorithm_version="context-projection-v3",
            activate=False,
        )
        domain = request.to_domain(UUID(int=12345))
        assert isinstance(domain, RebuildRequest)
        assert domain.thread_id == "thread-x"
        assert domain.from_seq == 2 and domain.to_seq == 9
        assert domain.algorithm_version == "context-projection-v3"
        assert domain.activate is False
