from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any
from uuid import uuid4

import httpx
import pytest
import redis
from adapter.db.collaboration_dispatch import DjangoTeammateDispatcher
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import ReviewConfirmation, Session, Teammate
from adapter.events.consumer import EventConsumer
from adapter.runtime.client import HttpAgentRuntimeGateway
from application.collaboration.dispatch import DispatchTeammateRuns
from application.events.use_case import DispatchTaskEvents
from asgiref.sync import sync_to_async
from collaboration.config import Settings as CollaborationSettings
from collaboration.main import CollaborationApplication
from compound.config import Settings as CompoundSettings
from compound.main import CompoundLibraryApplication
from config.asgi import application as control_plane
from django.conf import settings
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field, PrivateAttr
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.collaboration import TeammateRunCoordinator
from runtime.app.config import Settings
from runtime.app.events import RedisEventWriter
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.main import RuntimeApplication
from runtime.app.mcp import McpServerConfig, McpToolClient, McpToolRegistry
from runtime.app.operations import InMemoryOperationStore
from runtime.app.review.classifier import ScriptedReviewClassifier
from runtime.app.review.model import ClassifierVerdict
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition
from runtime.app.skills.registry import SkillRegistry
from sextans.common import InternalToken, SessionEventStream
from sextans.contracts import ReviewDecision, RuntimeMessage, RuntimeRunRequest
from test_collaboration_mcp import LiveHttpService
from test_mcp_http import InMemoryCompoundRepository
from testsupport.rbac_fixtures import tenants, users

SECRET = "test-internal-jwt-secret-for-confirmation-e2e"


class ArchiveOutageRecorder:
    """Archive recorder that fails when a model response is recorded."""

    def __init__(self) -> None:
        self._delegate = InMemoryArchiveRecorder()

    async def append(self, draft):
        if draft.kind == "model.response":
            raise ConnectionError("archive unavailable")
        return await self._delegate.append(draft)

    async def list_records(self, session_id):
        return await self._delegate.list_records(session_id)


class CountingCompoundRepository:
    """Compound repository that records search queries against its delegate."""

    def __init__(self) -> None:
        self._delegate = InMemoryCompoundRepository()
        self.search_calls: list[tuple[str, str]] = []

    async def search(self, tenant_id, criteria):
        self.search_calls.append((str(tenant_id), criteria.query))
        return await self._delegate.search(tenant_id, criteria)

    async def get(self, tenant_id, compound_id):
        return await self._delegate.get(tenant_id, compound_id)

    async def upsert_many(self, tenant_id, compounds) -> int:
        return await self._delegate.upsert_many(tenant_id, compounds)

    async def ping(self) -> bool:
        return await self._delegate.ping()


class ConfirmationScenarioModel(BaseChatModel):
    """Scripted tool model for the parallel human-confirmation acceptance scenario."""

    delegated: dict[str, dict] = Field(default_factory=dict)
    teammate_names: dict[str, str] = Field(default_factory=dict)
    _scripted: ScriptedToolModel = PrivateAttr()

    def model_post_init(self, __context: Any) -> None:
        self._scripted = ScriptedToolModel(
            turn_builder=lambda messages, _index, _thread_id: self._turn_for(messages)
        )

    @property
    def _llm_type(self) -> str:
        return "scripted-tool-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._scripted._generate(messages)

    async def _astream(self, messages, *args, **kwargs):
        async for chunk in self._scripted._astream(messages, *args, **kwargs):
            yield chunk

    def _turn_for(self, messages):
        human = next(
            (
                message.content
                for message in reversed(messages)
                if isinstance(message, HumanMessage)
            ),
            "",
        )
        if "主助手" not in human:
            payloads = []
            for message in reversed(messages):
                if isinstance(message, HumanMessage):
                    break
                if isinstance(message, ToolMessage):
                    payload = json.loads(message.content)
                    if isinstance(payload, dict) and "error" in payload:
                        return AIMessage(content=f"工具失败：{payload['error']}")
                    payloads.append(payload)
            payloads.reverse()
            if "初始化待命" in human:
                return AIMessage(content="协作者已就绪")
            if "危险任务" in human:
                if any("items" in payload for payload in payloads):
                    return AIMessage(content="危险调查完成")
                confirmed = "确认后危险任务" in human
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "search_compounds",
                            "args": {"query": "丙烷"},
                            "id": "confirmed-search" if confirmed else "dangerous-search",
                        }
                    ],
                )
            if any("message" in payload for payload in payloads):
                return AIMessage(content="安全调查完成")
            tasks = [
                task
                for payload in payloads
                for task in (payload if "title" in payload else payload.get("tasks", []))
            ]
            own = next((task for task in tasks if task.get("title") == "安全任务"), None)
            if own is None or own["status"] != "completed":
                if own is None:
                    return AIMessage(
                        content="",
                        tool_calls=[{"name": "list_team_tasks", "args": {}, "id": "safe-board"}],
                    )
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "update_team_task",
                            "args": {
                                "task_id": own["id"],
                                "expected_version": own["version"],
                                "status": "completed",
                                "result": "安全调查结论",
                            },
                            "id": "safe-complete",
                        }
                    ],
                )
            dangerous = next(task for task in tasks if task["title"] == "危险任务")
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "send_team_message",
                        "args": {
                            "task_id": own["id"],
                            "recipient_actor_id": dangerous["assignee_actor_id"],
                            "content": "安全协作者已独立完成",
                        },
                        "id": "safe-message",
                    }
                ],
            )
        payloads = []
        for message in reversed(messages):
            if isinstance(message, HumanMessage):
                break
            if isinstance(message, ToolMessage):
                payload = json.loads(message.content)
                if "teammate" in payload and "name" in payload["teammate"]:
                    self.delegated[message.tool_call_id] = payload["teammate"]
                if isinstance(payload, dict) and "error" in payload:
                    return AIMessage(content=f"工具失败：{payload['error']}")
                payloads.append(payload)
        payloads.reverse()
        if "继续处理" in human:
            return AIMessage(content="主助手仍接收用户消息")
        teammates = [payload["teammate"] for payload in payloads if "teammate" in payload]
        tasks = [
            task
            for payload in payloads
            for task in (payload if "title" in payload else payload.get("tasks", []))
        ]
        if not any(payload.get("skill_id") == "molecule_screening" for payload in payloads):
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "activate_skill",
                        "args": {"skill_id": "molecule_screening"},
                        "id": "activate-molecule-screening",
                    }
                ],
            )
        if "创建两个协作者" in human and len(teammates) < 2:
            dangerous = not teammates
            name = "危险调查员" if dangerous else "安全调查员"
            call_id = "create-dangerous" if dangerous else "create-safe"
            self.teammate_names[call_id] = name
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "create_teammate",
                        "args": {
                            "name": "危险调查员" if dangerous else "安全调查员",
                            "task": "初始化待命",
                            "tools": ["search_compounds"] if dangerous else ["send_team_message"],
                            "context_refs": [],
                            "budget": {"max_tool_calls": 5, "timeout_seconds": 30},
                        },
                        "id": "create-dangerous" if dangerous else "create-safe",
                    }
                ],
            )
        if "再次指派危险工作：" in human:
            teammates = json.loads(human.split("再次指派危险工作：", 1)[1])
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "create_team_task",
                        "args": {
                            "title": "确认后危险任务",
                            "detail": "确认后危险任务",
                            "assignee_actor_id": next(
                                teammate["actor_id"]
                                for teammate in teammates
                                if teammate["name"] == "危险调查员"
                            ),
                        },
                        "id": "task-confirmed-dangerous",
                    }
                ],
            )
        if "指派：" in human:
            teammates = json.loads(human.split("指派：", 1)[1])
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "create_team_task",
                        "args": {
                            "title": title,
                            "detail": title,
                            "assignee_actor_id": next(
                                teammate["actor_id"]
                                for teammate in teammates
                                if teammate["name"] == name
                            ),
                        },
                        "id": f"task-{title}",
                    }
                    for title, name in (("危险任务", "危险调查员"), ("安全任务", "安全调查员"))
                ],
            )
        return AIMessage(content="主助手仍接收用户消息")


class TestConfirmationE2e:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    async def test_live_parallel_gate_confirm_and_replay(self) -> None:
        member = await sync_to_async(
            lambda: users.create(tenant=tenants.create(), password="secret"), thread_sensitive=True
        )()
        task_id = uuid4()
        await sync_to_async(Session.objects.using("session").create, thread_sensitive=True)(
            id=task_id,
            tenant_id=member.tenant_id,
            user_id=member.id,
            kind="research_task",
            status="active",
            title="并行人工确认",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        original_jwt_secret = settings.INTERNAL_JWT_SECRET
        original_runtime_url = settings.AGENT_RUNTIME_URL
        original_redis_url = settings.REDIS_URL
        redis_url = f"{original_redis_url.rsplit('/', 1)[0]}/11"
        redis_client = redis.Redis.from_url(redis_url)
        settings.REDIS_URL = redis_url
        settings.INTERNAL_JWT_SECRET = SECRET
        settings.AGENT_RUNTIME_URL = "http://runtime-not-yet-started"
        cp = LiveHttpService(control_plane, lifespan="off")
        await cp.start()
        collaboration = LiveHttpService(
            CollaborationApplication(
                CollaborationSettings(internal_jwt_secret=SECRET, control_plane_url=cp.base_url)
            ).app
        )
        await collaboration.start()
        compound_repository = CountingCompoundRepository()
        compound = LiveHttpService(
            CompoundLibraryApplication(
                CompoundSettings(
                    database_url="postgresql://unused:unused@localhost:5432/unused",
                    internal_jwt_secret=SECRET,
                ),
                repository=compound_repository,
            ).app
        )
        await compound.start()
        catalog = ToolCatalog.default()
        registry = McpToolRegistry(
            [
                McpToolClient(
                    McpServerConfig(
                        name="collaboration",
                        url=f"{collaboration.base_url}/mcp",
                        scope="mcp:collaboration",
                        max_retries=0,
                    ),
                    SECRET,
                ),
                McpToolClient(
                    McpServerConfig(
                        name="compound",
                        url=f"{compound.base_url}/mcp",
                        scope="mcp:compound",
                        max_retries=0,
                    ),
                    SECRET,
                ),
            ],
            catalog,
        )
        await registry.discover()
        events = RedisEventWriter(redis_url, ttl_seconds=300)
        policy = ReviewPolicy(
            DeterministicReviewRules.default(SkillRegistry.default(), catalog),
            ScriptedReviewClassifier(
                {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "危险查询需确认")}
            ),
        )
        operations = InMemoryOperationStore()
        main_policy = ReviewPolicy(
            DeterministicReviewRules.default(SkillRegistry([]), catalog),
            ScriptedReviewClassifier(
                {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "危险查询需确认")}
            ),
        )
        graphs = [
            ReActGraph(
                ConfirmationScenarioModel(),
                tools=registry.invokers(),
                checkpointer=InMemorySaver(),
                operations=operations,
                archive=InMemoryArchiveRecorder(),
                catalog=catalog,
                events=events,
                policy=main_policy if index == 0 else policy,
            ).compile()
            for index in range(2)
        ]
        runtime_service = RuntimeApplication(
            replace(
                Settings.from_env(),
                internal_jwt_secret=SECRET,
            )
        )
        runtime_service._orchestrator = RunOrchestrator(
            graphs[0], events, operations=operations, archive=InMemoryArchiveRecorder()
        )
        runtime_service._teammates = TeammateRunCoordinator(
            RunOrchestrator(
                graphs[1], events, operations=operations, archive=InMemoryArchiveRecorder()
            )
        )
        runtime = LiveHttpService(runtime_service.app, lifespan="off")
        await runtime.start()
        settings.AGENT_RUNTIME_URL = runtime.base_url
        consumer = EventConsumer(
            redis_url=redis_url, group=f"confirmation-e2e-{task_id}", claim_idle_ms=0
        )
        client = httpx.AsyncClient(
            base_url=cp.base_url, follow_redirects=True, timeout=15, trust_env=False
        )

        async def advance():
            await sync_to_async(
                DispatchTeammateRuns(DjangoTeammateDispatcher(), HttpAgentRuntimeGateway()).execute
            )()
            await sync_to_async(consumer.poll_once, thread_sensitive=True)(block_ms=1)
            await sync_to_async(
                DispatchTaskEvents(DjangoEventRepository(), HttpAgentRuntimeGateway()).execute
            )(task_id)

        try:
            response = await client.get("/api/auth/me")
            token = client.cookies.get("csrftoken")
            response = await client.post(
                "/api/auth/login",
                json={"username": member.username, "password": "secret"},
                headers={"X-CSRFToken": token},
            )
            assert response.status_code == 200, response.text
            token = client.cookies.get("csrftoken")
            response = await client.post(
                f"/api/sessions/{task_id}/messages",
                json={"content": "主助手：创建两个协作者并查询协作者身份"},
                headers={"Idempotency-Key": "confirmation-e2e-main", "X-CSRFToken": token},
            )
            assert response.status_code == 202, response.text
            for _ in range(40):
                await advance()
                teammates = (await client.get(f"/api/sessions/{task_id}/teammates")).json()[
                    "teammates"
                ]
                if len(teammates) == 2:
                    break
                await asyncio.sleep(0.05)
            assert len(teammates) == 2
            response = await client.post(
                f"/api/sessions/{task_id}/messages",
                json={"content": f"主助手：指派：{json.dumps(teammates)}"},
                headers={"Idempotency-Key": "confirmation-e2e-assign", "X-CSRFToken": token},
            )
            assert response.status_code == 202, response.text
            gate = None
            deadline = asyncio.get_running_loop().time() + 15
            while asyncio.get_running_loop().time() < deadline:
                await advance()
                gate = await sync_to_async(
                    ReviewConfirmation.objects.using("session")
                    .filter(session_id=task_id, status="pending")
                    .first,
                    thread_sensitive=True,
                )()
                if gate is not None:
                    break
                await asyncio.sleep(0.05)
            assert gate is not None, "public confirmation gate was not observed"
            dangerous_actor = gate.actor_id
            safe_member = await sync_to_async(
                Teammate.objects.using("session")
                .filter(task_id=task_id)
                .exclude(actor_id=dangerous_actor)
                .get,
                thread_sensitive=True,
            )()
            for _ in range(40):
                await advance()
                safe_member = await sync_to_async(
                    Teammate.objects.using("session").get, thread_sensitive=True
                )(id=safe_member.id)
                board = (await client.get(f"/api/sessions/{task_id}/team-board")).json()
                if safe_member.status == "completed" and any(
                    "安全协作者已独立完成" in item["content"] for item in board["messages"]
                ):
                    break
                await asyncio.sleep(0.05)
            assert safe_member.status == "completed"
            assert any("安全协作者已独立完成" in item["content"] for item in board["messages"]), {
                "board": board,
                "operations": [
                    (key, value.tool_name, value.status, value.work_id, value.output, value.error)
                    for key, value in operations._operations.items()
                ],
                "teammates": (await client.get(f"/api/sessions/{task_id}/teammates")).json(),
            }
            gate = await sync_to_async(
                ReviewConfirmation.objects.using("session").get, thread_sensitive=True
            )(id=gate.id)
            assert gate.status == "pending"
            assert compound_repository.search_calls == []
            async with client.stream(
                "GET", f"/api/sessions/{task_id}/events?after=0-0"
            ) as event_response:
                assert event_response.status_code == 200
                sse_events = []
                async for line in event_response.aiter_lines():
                    if line.startswith("data: "):
                        sse_events.append(json.loads(line[6:]))
                        if any(event["type"] == "interrupt.requested" for event in sse_events):
                            break
            requested = next(
                event["data"] for event in sse_events if event["type"] == "interrupt.requested"
            )
            assert requested["actor_id"] == dangerous_actor
            assert requested["run_id"] == gate.run_id
            assert requested["reviews"][0]["tool_call_id"] == "dangerous-search"
            board = (await client.get(f"/api/sessions/{task_id}/team-board")).json()
            tasks = {task["title"]: task for task in board["tasks"]}
            assert tasks["安全任务"]["status"] == "completed"
            assert tasks["危险任务"]["status"] != "completed"
            assert any("安全协作者已独立完成" in item["content"] for item in board["messages"])
            response = await client.post(
                f"/api/sessions/{task_id}/messages",
                json={"content": "主助手：继续处理"},
                headers={"Idempotency-Key": "confirmation-e2e-followup", "X-CSRFToken": token},
            )
            assert response.status_code == 202, response.text
            for _ in range(30):
                await advance()
                public_messages = (await client.get(f"/api/sessions/{task_id}/messages")).json()[
                    "messages"
                ]
                if any(
                    "主助手仍接收用户消息" in str(message.get("content", ""))
                    for message in public_messages
                ):
                    break
                await asyncio.sleep(0.05)
            assert any(
                "主助手仍接收用户消息" in str(message.get("content", ""))
                for message in public_messages
            ), public_messages
            rejected_id = gate.interrupt_id
            headers = {"Idempotency-Key": "reject-gate", "X-CSRFToken": token}
            response = await client.post(
                f"/api/sessions/{task_id}/interrupts/{rejected_id}/resume",
                json={"action": "reject", "expected_version": 1},
                headers=headers,
            )
            assert response.status_code == 202, response.text
            for _ in range(30):
                await advance()
                gate = await sync_to_async(
                    ReviewConfirmation.objects.using("session").get, thread_sensitive=True
                )(id=gate.id)
                if gate.status == "resolved":
                    break
                await asyncio.sleep(0.05)
            assert gate.status == "resolved"
            assert gate.decision["action"] == "reject"
            assert compound_repository.search_calls == []

            teammates = (await client.get(f"/api/sessions/{task_id}/teammates")).json()["teammates"]
            response = await client.post(
                f"/api/sessions/{task_id}/messages",
                json={"content": f"主助手：再次指派危险工作：{json.dumps(teammates)}"},
                headers={"Idempotency-Key": "confirmation-e2e-second-task", "X-CSRFToken": token},
            )
            assert response.status_code == 202, response.text
            second_gate = None
            deadline = asyncio.get_running_loop().time() + 15
            while asyncio.get_running_loop().time() < deadline:
                await advance()
                second_gate = await sync_to_async(
                    ReviewConfirmation.objects.using("session")
                    .filter(session_id=task_id, actor_id=dangerous_actor, status="pending")
                    .exclude(interrupt_id=rejected_id)
                    .first,
                    thread_sensitive=True,
                )()
                if second_gate is not None:
                    break
                await asyncio.sleep(0.05)
            assert second_gate is not None, "second dangerous task did not reach confirmation"
            assert second_gate.reviews[0]["tool_call_id"] == "confirmed-search"
            assert compound_repository.search_calls == []
            gate = second_gate
            headers = {"Idempotency-Key": "confirm-gate", "X-CSRFToken": token}
            response = await client.post(
                f"/api/sessions/{task_id}/interrupts/{gate.interrupt_id}/resume",
                json={"action": "confirm", "expected_version": 1},
                headers=headers,
            )
            assert response.status_code == 202, response.text
            first_run = response.json()["run_id"]
            for _ in range(30):
                await advance()
                gate = await sync_to_async(
                    ReviewConfirmation.objects.using("session").get, thread_sensitive=True
                )(id=gate.id)
                if gate.status == "resolved" and len(compound_repository.search_calls) == 1:
                    break
                await asyncio.sleep(0.05)
            assert gate.status == "resolved"
            assert len(compound_repository.search_calls) == 1
            replay = await client.post(
                f"/api/sessions/{task_id}/interrupts/{gate.interrupt_id}/resume",
                json={"action": "confirm", "expected_version": 1},
                headers=headers,
            )
            assert replay.status_code == 202, replay.text
            assert replay.json()["run_id"] == first_run
            assert len(compound_repository.search_calls) == 1
        finally:
            replay_key = SessionEventStream.key(task_id)
            durable_key = SessionEventStream.durable_key(task_id)
            await sync_to_async(consumer.redis_client.delete)(replay_key, durable_key)
            await sync_to_async(consumer.redis_client.zrem)(
                SessionEventStream.registry_key(), replay_key
            )
            await sync_to_async(consumer.redis_client.zrem)(
                SessionEventStream.durable_registry_key(), durable_key
            )
            await client.aclose()
            await runtime_service._teammate_runs.aclose()
            await runtime_service._runs.aclose()
            settings.INTERNAL_JWT_SECRET = original_jwt_secret
            settings.AGENT_RUNTIME_URL = original_runtime_url
            settings.REDIS_URL = original_redis_url
            await events.close()
            redis_client.close()
            await runtime.stop()
            await compound.stop()
            await collaboration.stop()

    async def test_live_runtime_archive_outage_prevents_tool_side_effects(self) -> None:
        calls = []
        redis_url = f"{settings.REDIS_URL.rsplit('/', 1)[0]}/11"
        events = RedisEventWriter(redis_url, ttl_seconds=300)
        archive = ArchiveOutageRecorder()
        catalog = ToolCatalog([ToolDefinition("search_compounds", "compound", {"type": "object"})])
        graph = ReActGraph(
            ScriptedToolModel(
                turns=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "search_compounds",
                                "args": {"query": "不得执行"},
                                "id": "archive-blocked-call",
                            }
                        ],
                    )
                ]
            ),
            tools={"search_compounds": lambda args: calls.append(args)},
            checkpointer=InMemorySaver(),
            events=events,
            archive=archive,
            catalog=catalog,
        ).compile()
        operations = InMemoryOperationStore()
        orchestrator = RunOrchestrator(graph, events, operations=operations, archive=archive)
        runtime_service = RuntimeApplication(
            replace(
                Settings.from_env(),
                internal_jwt_secret=SECRET,
            )
        )
        runtime_service._orchestrator = orchestrator
        runtime_service._teammates = TeammateRunCoordinator(orchestrator)
        runtime = LiveHttpService(runtime_service.app, lifespan="off")
        await runtime.start()
        actor_id = f"teammate:{uuid4()}"
        request = RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "危险操作"}]
            ),
            request_id="archive-outage",
            execution_id=actor_id,
            actor_kind="teammate",
            actor_id=actor_id,
            allowed_tools=["search_compounds"],
        )
        token = InternalToken.issue(
            secret=SECRET,
            tenant_id=str(request.tenant_id),
            user_id=str(request.user_id),
            request_id=request.request_id,
            scope="runtime:run",
            actor_kind=request.actor_kind,
            actor_id=request.actor_id,
            session_id=str(request.session_id),
        )
        try:
            async with httpx.AsyncClient(
                base_url=runtime.base_url, timeout=5, trust_env=False
            ) as client:
                response = await client.post(
                    f"/internal/sessions/{request.session_id}/runs",
                    json=request.model_dump(mode="json"),
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert response.status_code == 202, response.text
            await asyncio.gather(*list(runtime_service._teammate_runs.tasks))
            assert calls == []
            records = await events._client.xrange(SessionEventStream.key(request.session_id))
            payloads = [json.loads(fields["event"]) for _event_id, fields in records]
            error = next(payload for payload in payloads if payload["type"] == "error")
            assert error["data"]["code"] == "UPSTREAM_UNAVAILABLE"
            assert any(
                payload["type"] == "session.status"
                and payload["data"]["status"] == "archive_failed"
                for payload in payloads
            )
        finally:
            await runtime_service._teammate_runs.aclose()
            await runtime.stop()
            await events._client.delete(
                SessionEventStream.key(request.session_id),
                SessionEventStream.durable_key(request.session_id),
            )
            await events._client.zrem(
                SessionEventStream.registry_key(), SessionEventStream.key(request.session_id)
            )
            await events._client.zrem(
                SessionEventStream.durable_registry_key(),
                SessionEventStream.durable_key(request.session_id),
            )
            await events.close()
