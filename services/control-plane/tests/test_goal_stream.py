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
from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.test import Client
from psycopg_pool import AsyncConnectionPool
from runtime.app.goal_budget import GoalMeter, current_account
from runtime.app.llm import LangChainChatModel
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
        self.goal = self.client.post(
            self.url,
            {"objective": "检索", "request_id": str(uuid4()), "budget": 100},
            content_type="application/json",
        ).json()["goal"]
        self.control = f"{self.url}/{self.goal['id']}"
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
        return httpx.Response(response.status_code, content=response.content)

    def start(self):
        self.run = str(uuid4())
        request = self.events.dispatch(self.task, self.run).request
        assert request and self.events.deliver_pending_run(self.run, lambda _: None)
        meter = GoalMeter(
            "http://control", settings.INTERNAL_JWT_SECRET, httpx.MockTransport(self.handle)
        )
        return meter.bind(request.model_dump(mode="json"), self.run)

    @async_to_sync
    async def interrupt(self, account, action):
        provider = LLMProvider(
            ProviderSettings.from_env(
                {
                    "LLM_PROVIDER": "openai_compatible",
                    "VLLM_BASE_URL": "http://vllm:8000",
                    "MODEL_NAME": "main-model",
                }
            ),
            OpenAICompatibleChatProvider(transport=httpx.MockTransport(self.handle)),
            ScriptedEmbeddingProvider(),
        )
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
