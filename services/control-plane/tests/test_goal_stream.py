import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from adapter.db.collaboration_dispatch import DjangoTeammateDispatcher
from adapter.db.event_repository import DjangoEventRepository
from adapter.events.consumer import EventConsumer
from application.collaboration.dispatch import DispatchTeammateRuns
from application.events.model import EventInput
from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.test import Client
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.goal_budget import GoalMeter, current_account
from runtime.app.graph import ReActGraph
from runtime.app.llm import LangChainChatModel
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from sextans.common import InternalToken
from sextans.contracts import SSEEvent
from sextans.llm.provider import (
    LLMProvider,
    ModelPurpose,
    OpenAICompatibleChatProvider,
    ProviderSettings,
    ScriptedEmbeddingProvider,
)
from test_collaboration_api import RecordingTeammateRuntime
from test_collaboration_api import TestCollaborationApi as CollaborationFixtures
from testsupport.rbac_fixtures import tenants, users


@pytest.mark.django_db(databases=["default", "session"])
class TestGoalStream:
    @pytest.fixture(autouse=True)
    def setup_goal(self):
        self.client = Client()
        self.owner = users.create(tenant=tenants.create())
        users.login(self.client, self.owner)
        self.task = self.client.post("/api/sessions", {}, content_type="application/json").json()[
            "session"
        ]["id"]
        self.url = f"/api/sessions/{self.task}/goals"
        goal = self.client.post(
            self.url,
            {"objective": "检索", "request_id": str(uuid4()), "budget": 100},
            content_type="application/json",
        ).json()["goal"]
        self.control = f"{self.url}/{goal['id']}"
        self.events = DjangoEventRepository()

    async def hanging_stream(self):
        yield b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n'
        await asyncio.Event().wait()

    async def handle(self, request):
        if request.url.host != "control":
            return httpx.Response(
                200, content=self.hanging_stream(), headers={"Content-Type": "text/event-stream"}
            )
        response = await sync_to_async(Client().post)(
            request.url.path,
            request.content,
            content_type="application/json",
            HTTP_AUTHORIZATION=request.headers["Authorization"],
        )
        return httpx.Response(
            response.status_code, content=response.content, headers=response.headers
        )

    def start(self):
        self.run = str(uuid4())
        request = self.events.dispatch(self.task, self.run).request
        assert request and self.events.deliver_pending_run(self.run, lambda _: None)
        self.request = request
        meter = GoalMeter(
            "http://control", settings.INTERNAL_JWT_SECRET, httpx.MockTransport(self.handle)
        )
        return meter.bind(request.model_dump(mode="json"), self.run)

    def provider(self, handler):
        return LLMProvider(
            ProviderSettings.from_env(
                {
                    "LLM_PROVIDER": "openai_compatible",
                    "VLLM_BASE_URL": "http://vllm:8000",
                    "MODEL_NAME": "main-model",
                }
            ),
            OpenAICompatibleChatProvider(transport=httpx.MockTransport(handler)),
            ScriptedEmbeddingProvider(),
        )

    @async_to_sync
    async def interrupt(self, account, action):
        provider = self.provider(self.handle)
        model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
        started = asyncio.Event()

        async def consume():
            current_account.set(account)
            async for chunk in model.astream("检索"):
                if chunk.content:
                    started.set()

        task = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            if action == "pause":
                response = await sync_to_async(self.client.post)(f"{self.control}/pause")
                assert response.json()["goal"]["status"] == "paused"
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(task, timeout=0.01)
        finally:
            await provider.aclose()

    def test_pause_mid_stream_can_resume(self):
        self.interrupt(self.start(), "pause")
        response = self.client.post(f"{self.control}/resume")
        assert response.status_code == 200
        assert response.json()["goal"]["status"] == "running"

    def test_timeout_retries_before_pausing(self, settings):
        settings.GOAL_RETRY_SECONDS = 0
        settings.GOAL_RETRY_LIMIT = 1
        for status in ("running", "paused"):
            self.interrupt(self.start(), "timeout")
            for kind, data in [
                ("error", {"code": "TIMEOUT", "message": "timeout"}),
                ("session.status", {"status": "idle"}),
            ]:
                EventConsumer().handle_event(
                    SSEEvent(
                        id=str(uuid4()),
                        session_id=self.task,
                        type=kind,
                        created_at=datetime.now(UTC),
                        data={"tenant_id": str(self.owner.tenant_id), "run_id": self.run, **data},
                    )
                )
            saved = self.client.get(self.url).json()["goals"][0]
            assert saved["status"] == status and not saved["usage_unresolved"]
        assert "耗尽 1 次重试" in saved["notice"]

    def test_abandoned_admission_allows_continuation_and_late_usage(self, settings):
        settings.RUN_TIMEOUT_SECONDS = 0
        account = self.start()
        call = str(uuid4())
        async_to_sync(account.admit)(call)
        response = self.client.post(
            f"{self.control}/budget", {"budget": 200}, content_type="application/json"
        )
        assert response.json()["goal"]["status"] == "running"
        for _ in range(2):
            async_to_sync(account.settle)(call, 25)
        assert self.client.get(self.url).json()["goals"][0]["used"] == 25

    def test_main_call_while_teammate_settlement_in_flight(self):

        account = self.start()
        CollaborationFixtures().call_create(self.task, self.owner.tenant_id, self.owner.id)
        runtime = RecordingTeammateRuntime()
        assert DispatchTeammateRuns(DjangoTeammateDispatcher(), runtime).execute() == 1
        self.overlap(account, runtime.started[0])
        saved = self.client.get(self.url).json()["goals"][0]
        assert saved["status"] == "running" and saved["used"] == 35

    @async_to_sync
    async def overlap(self, account, teammate):

        pending = asyncio.Event()
        release = asyncio.Event()
        first, second = str(uuid4()), str(uuid4())

        async def hold(request):
            payload = json.loads(request.content)
            if payload.get("call_id") == first and "tokens" in payload:
                pending.set()
                await release.wait()
            return await self.handle(request)

        db = settings.DATABASES["session"]
        async with AsyncConnectionPool(
            kwargs=dict(
                dbname=db["NAME"],
                host=db["HOST"],
                port=db["PORT"],
                user=db["USER"],
                password=db["PASSWORD"],
            ),
            open=False,
        ) as pool:
            async with pool.connection() as conn:
                await conn.execute("CREATE SCHEMA IF NOT EXISTS runtime_checkpoint")
            meter = GoalMeter(
                "http://control", settings.INTERNAL_JWT_SECRET, httpx.MockTransport(hold), pool
            )
            await meter.setup()
            main = meter.bind(account.state, account.run)
            team = meter.bind(
                dict(account.state, actor_id=teammate.actor_id, actor_kind="teammate"),
                teammate.run_id,
            )
            await team.admit(first)
            delivery = asyncio.create_task(team.settle(first, 15))
            try:
                await asyncio.wait_for(pending.wait(), timeout=5)
                await main.admit(second)
                await main.settle(second, 20)
            finally:
                release.set()
                await delivery

    async def emit(self, session_id, event_type, data):
        self.stream.append((event_type, data))
        return str(len(self.stream))

    def next_run(self, mode):
        idle = next(
            data
            for kind, data in self.stream
            if kind == "session.status" and data["status"] == "idle"
        )
        EventConsumer().handle_event(
            SSEEvent(
                id=str(uuid4()),
                session_id=self.task,
                type="session.status",
                created_at=datetime.now(UTC),
                data=idle,
            )
        )
        if mode == "exhaust":
            self.client.post(
                f"{self.control}/budget", {"budget": 500}, content_type="application/json"
            )
            assert self.client.post(f"{self.control}/resume").status_code == 200
        else:
            assert self.client.post(f"{self.control}/cancel").status_code == 200
            self.events.receive(
                EventInput(
                    research_task_id=self.task,
                    actor_kind="user",
                    actor_id=str(self.owner.id),
                    type="user.message.received",
                    correlation_id="chat",
                    payload={"content": [{"type": "text", "text": "继续讨论"}]},
                )
            )
        self.start()
        if mode == "missing":
            assert not self.request.goal and self.request.message

    @async_to_sync
    async def read_goal(self, account, mode, *, restart=False):
        self.stream = []
        self.prompts = []

        async def handler(request):
            payload = json.loads(request.content)
            if self.request.message and self.request.goal and self.prompts:
                assert not payload.get("tools")
            self.prompts.append(payload["messages"])
            delta = {"content": "已读取"}
            if len(self.prompts) == 1 or (mode == "unexpected_tool" and len(self.prompts) == 2):
                if mode == "manual":
                    await sync_to_async(self.client.post)(f"{self.control}/pause")
                if mode == "revise":
                    await sync_to_async(self.client.post)(
                        f"/api/sessions/{self.task}/messages",
                        {"content": "请修改自主目标为给出实验依据"},
                        content_type="application/json",
                    )
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "read",
                            "type": "function",
                            "function": {"name": "get_goal", "arguments": "{}"},
                        }
                    ]
                }
            chunks = [{"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}]
            if mode != "missing":
                chunks.append(
                    {
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 100 if mode in {"exhaust", "unexpected_tool"} else 1,
                            "completion_tokens": 1,
                        },
                    }
                )
            body = (
                "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            )
            return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})

        provider = self.provider(handler)
        try:
            model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
            archive = InMemoryArchiveRecorder()
            db = settings.DATABASES["session"]
            for attempt in range(2 if restart else 1):
                if attempt:
                    await sync_to_async(self.next_run)(mode)
                async with AsyncConnectionPool(
                    kwargs=dict(
                        dbname=db["NAME"],
                        host=db["HOST"],
                        port=db["PORT"],
                        user=db["USER"],
                        password=db["PASSWORD"],
                        options="-c search_path=runtime_checkpoint",
                        autocommit=True,
                        row_factory=dict_row,
                        prepare_threshold=0,
                    ),
                    open=False,
                ) as pool:
                    async with pool.connection() as conn:
                        await conn.execute("CREATE SCHEMA IF NOT EXISTS runtime_checkpoint")
                    saver = AsyncPostgresSaver(pool)
                    await saver.setup()
                    graph = ReActGraph(
                        model,
                        checkpointer=saver,
                        archive=archive,
                        catalog=ToolCatalog([ToolCatalog.default().get("get_goal")]),
                    ).compile()
                    runtime = RunOrchestrator(
                        graph, self, goal_meter=account.meter, archive=archive
                    )
                    await runtime.run(self.request, self.run)
        finally:
            await provider.aclose()

    @pytest.mark.parametrize("mode", ["missing", "exhaust"])
    def test_settlement_pauses_before_next_call_without_error(self, mode):
        self.read_goal(self.start(), mode)
        assert self.client.get(self.url).json()["goals"][0]["status"] == "paused"
        assert len(self.prompts) == 1
        assert not [data for kind, data in self.stream if kind == "error"]
        assert any(
            kind == "session.status" and data["status"] == "idle" for kind, data in self.stream
        )

    def test_revision_reaches_get_goal_and_next_prompt(self):
        self.read_goal(self.start(), "revise")
        assert len(self.prompts) == 2
        prompt = self.prompts[-1]
        result = next(m for m in prompt if m["role"] == "tool")
        goal = json.loads(result["content"])["goal"]
        assert goal["revision"] == 2 and goal["objective"] == "给出实验依据"
        assert any("给出实验依据" in m["content"] for m in prompt if m["role"] == "user")
        assert not self.report(1)["ok"]
        assert self.report(2)["ok"]

    def report(self, revision):
        token = InternalToken.issue(
            secret=settings.INTERNAL_JWT_SECRET,
            tenant_id=str(self.owner.tenant_id),
            user_id=str(self.owner.id),
            session_id=self.task,
            request_id=self.run,
            actor_id="main",
            actor_kind="main_assistant",
            scope="runtime:goal",
        )
        return (
            Client()
            .post(
                f"/internal/research-tasks/{self.task}/goal",
                {
                    "id": self.request.goal["id"],
                    "revision": revision,
                    "tool": "update_goal_progress",
                    "args": {"progress": "实验依据已核查"},
                },
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            .json()
        )

    @pytest.mark.parametrize("mode", ["missing", "exhaust"])
    def test_restart_after_budget_pause_pairs_interrupted_tool_before_next_call(self, mode):
        self.read_goal(self.start(), mode, restart=True)
        assert len(self.prompts) == 2
        assert not [data for kind, data in self.stream if kind == "error"]
        prompt = self.prompts[-1]
        calls = [i for i, message in enumerate(prompt) if message.get("tool_calls")]
        assert len(calls) == 1
        head = calls[0]
        result = prompt[head + 1]
        assert result["role"] == "tool"
        assert result["tool_call_id"] == prompt[head]["tool_calls"][0]["id"]
        assert any(kind == "message.completed" for kind, _ in self.stream)

    @pytest.mark.parametrize("mode", ["exhaust", "missing", "manual", "unexpected_tool"])
    def test_budget_pause_preserves_question_without_continuing_goal(self, mode):
        self.events.receive(
            EventInput(
                research_task_id=self.task,
                actor_kind="user",
                actor_id=str(self.owner.id),
                type="user.message.received",
                correlation_id="chat",
                payload={"content": [{"type": "text", "text": "进展如何？"}]},
            )
        )
        self.read_goal(self.start(), mode)
        assert self.request.message and self.request.goal
        assert self.client.get(self.url).json()["goals"][0]["status"] == "paused"
        assert not [data for kind, data in self.stream if kind == "error"]
        if mode == "manual":
            assert len(self.prompts) == 1
            return
        assert len(self.prompts) == 2
        assert sum(m["content"] == "进展如何？" for m in self.prompts[1]) == 1
        assert not any("自主目标（只读）" in str(m) for m in self.prompts[1])
        replies = [data for kind, data in self.stream if kind == "message.completed"]
        assert len(replies) == 1
        if mode == "unexpected_tool":
            assert "未继续调用工具" in replies[0]["content"][0]["text"]
        else:
            assert replies[0]["content"][0]["text"] == "已读取"
        assert replies[0]["status"] == "completed"
