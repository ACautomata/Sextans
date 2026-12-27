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
from adapter.db.session.models import Message, Session, Teammate
from adapter.events.consumer import EventConsumer
from adapter.runtime.client import HttpAgentRuntimeGateway
from application.collaboration.dispatch import DispatchTeammateRuns
from application.events.use_case import DispatchTaskEvents
from asgiref.sync import sync_to_async
from collaboration.config import Settings as CollaborationSettings
from collaboration.main import CollaborationApplication
from config.asgi import application as control_plane
from django.conf import settings
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ConfigDict, PrivateAttr
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.collaboration import TeammateRunCoordinator
from runtime.app.config import Settings
from runtime.app.events import RedisEventWriter
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.main import RuntimeApplication
from runtime.app.mcp import McpServerConfig, McpToolClient, McpToolRegistry
from runtime.app.operations import InMemoryOperationStore
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from sextans.common import SessionEventStream
from test_collaboration_mcp import LiveHttpService
from testsupport.rbac_fixtures import tenants, users

SECRET = "test-internal-jwt-secret"


class PrerequisiteConcurrency:
    """Tracks concurrent prerequisite teammate runs while a scripted model streams."""

    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0

    def enter(self) -> None:
        self.active += 1
        self.max_active = max(self.max_active, self.active)

    def leave(self) -> None:
        self.active -= 1


class TeamScenarioModel(BaseChatModel):
    """Scripted tool model that observes overlapping prerequisite runs while streaming."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    concurrency: PrerequisiteConcurrency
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
        text = next(
            (m.content for m in reversed(messages) if isinstance(m, HumanMessage)), ""
        )
        prerequisite = "甲调查" in text or "乙调查" in text
        if prerequisite:
            self.concurrency.enter()
        try:
            if prerequisite:
                await asyncio.sleep(0.5)
            async for chunk in self._scripted._astream(messages, *args, **kwargs):
                yield chunk
        finally:
            if prerequisite:
                self.concurrency.leave()

    def _turn_for(self, messages):

        last_human = max(
            (i for i, m in enumerate(messages) if isinstance(m, HumanMessage)), default=0
        )
        current = messages[last_human:]
        payloads = [json.loads(m.content) for m in current if isinstance(m, ToolMessage)]
        tools = []
        for payload in payloads:
            if not isinstance(payload, dict):
                continue
            for key in ("task", "teammate", "message"):
                if key in payload:
                    tools.append(payload[key])
            tools.extend(payload.get("tasks", []))
        teammates = [item for item in payloads if isinstance(item, dict) and "teammate" in item]
        teammates = [item["teammate"] for item in teammates]
        latest_tasks = {}
        for item in tools:
            if not isinstance(item, dict) or "title" not in item:
                continue
            current = latest_tasks.get(item["id"])
            if current is None or item["version"] > current["version"]:
                latest_tasks[item["id"]] = item
        tasks = list(latest_tasks.values())
        text = next((m.content for m in reversed(messages) if isinstance(m, HumanMessage)), "")
        if "初始化待命" in text:
            return AIMessage(content="协作者已就绪")
        if "待处理定向消息" in text:
            return AIMessage(content="甲收到乙的直接消息")
        if "团队任务状态更新" in text:
            board_tasks = [item for item in tasks if item["title"] in {"甲调查", "乙调查"}]
            if len(board_tasks) < 2 or any(
                item["status"] != "completed" for item in board_tasks
            ):
                return AIMessage(content="", tool_calls=[{
                    "name": "list_team_tasks", "args": {}, "id": "read-ready-tasks"
                }])
            if any(item["title"] == "汇总调查" for item in tasks):
                return AIMessage(content="主助手最终汇总")
        if any(name in text for name in ("甲调查", "乙调查", "汇总调查")):
            title = next(name for name in ("汇总调查", "乙调查", "甲调查") if name in text)
            own = next((item for item in tasks if item["title"] == title), None)
            if own is None:
                return AIMessage(content="", tool_calls=[{
                    "name": "list_team_tasks", "args": {}, "id": "read-own-task"
                }])
            if title == "乙调查" and not any(
                isinstance(item, dict) and "message" in item for item in payloads
            ):
                recipient = next(
                    item["assignee_actor_id"] for item in tasks if item["title"] == "甲调查"
                )
                return AIMessage(content="", tool_calls=[{
                    "name": "send_team_message",
                    "args": {
                        "task_id": own["id"],
                        "recipient_actor_id": recipient,
                        "content": "乙发给甲的直接消息",
                    },
                    "id": "direct-message",
                }])
            if own["status"] != "completed":
                result = "依赖解除后的最终调查" if title == "汇总调查" else f"{title}结论"
                return AIMessage(content="", tool_calls=[{
                    "name": "update_team_task",
                    "args": {
                        "task_id": own["id"],
                        "expected_version": own["version"],
                        "status": "completed",
                        "result": result,
                    },
                    "id": f"complete-{title}",
                }])
            return AIMessage(content=own.get("result") or f"{title}结论")
        created_tasks = [item for item in tasks if item["title"] == "汇总调查"]
        if len(created_tasks) == 1:
            return AIMessage(content="主助手最终汇总")
        if not tasks and len(teammates) < 2:
            index = len(teammates)
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "create_teammate",
                        "args": {
                            "name": f"调查员{'甲乙'[index]}",
                            "task": "初始化待命，等待后续看板任务",
                            "tools": ["send_team_message"],
                            "context_refs": [],
                            "budget": {"max_tool_calls": 5, "timeout_seconds": 30},
                        },
                        "id": f"create-{index}",
                    }
                ],
            )
        if len(tasks) < 2 and len(teammates) >= 2:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "create_team_task",
                        "args": {
                            "title": "甲调查",
                            "assignee_actor_id": teammates[0]["actor_id"],
                            "dependency_ids": [],
                        },
                        "id": "task-one",
                    },
                    {
                        "name": "create_team_task",
                        "args": {
                            "title": "乙调查",
                            "assignee_actor_id": teammates[1]["actor_id"],
                            "dependency_ids": [],
                        },
                        "id": "task-two",
                    },
                ],
            )
        board_tasks = [item for item in tasks if item["title"] in {"甲调查", "乙调查"}]
        if len(board_tasks) < 2:
            return AIMessage(content="", tool_calls=[{
                "name": "list_team_tasks", "args": {}, "id": "read-prerequisites"
            }])
        return AIMessage(content="", tool_calls=[{
            "name": "create_team_task",
            "args": {
                "title": "汇总调查",
                "assignee_actor_id": board_tasks[0]["assignee_actor_id"],
                "dependency_ids": [item["id"] for item in board_tasks],
            },
            "id": "task-dependent",
        }])



class TestTeamBoardE2e:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    async def test_two_teammates_message_dependency_release_and_main_summary(
        self,
    ) -> None:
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
            title="协作验收",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        original_jwt_secret = settings.INTERNAL_JWT_SECRET
        original_runtime_url = settings.AGENT_RUNTIME_URL
        settings.INTERNAL_JWT_SECRET = SECRET
        settings.AGENT_RUNTIME_URL = "http://runtime-not-yet-started"
        cp = LiveHttpService(control_plane, lifespan="off")
        await cp.start()
        mcp = LiveHttpService(
            CollaborationApplication(
                CollaborationSettings(internal_jwt_secret=SECRET, control_plane_url=cp.base_url)
            ).app
        )
        await mcp.start()
        catalog = ToolCatalog.default()
        registry = McpToolRegistry(
            [
                McpToolClient(
                    McpServerConfig(
                        name="collaboration",
                        url=f"{mcp.base_url}/mcp",
                        scope="mcp:collaboration",
                        max_retries=0,
                    ),
                    SECRET,
                )
            ],
            catalog,
        )
        await registry.discover()
        redis_url = f"{settings.REDIS_URL.rsplit('/', 1)[0]}/15"
        redis_client = redis.Redis.from_url(redis_url)
        redis_client.flushdb()
        events = RedisEventWriter(redis_url, ttl_seconds=300)
        main_operations = InMemoryOperationStore()
        teammate_operations = InMemoryOperationStore()
        concurrency = PrerequisiteConcurrency()

        main_model = TeamScenarioModel(concurrency=concurrency)
        teammate_model = TeamScenarioModel(concurrency=concurrency)
        main_graph = ReActGraph(
            main_model,
            tools=registry.invokers(),
            checkpointer=InMemorySaver(),
            operations=main_operations,
            archive=InMemoryArchiveRecorder(),
            catalog=catalog,
            events=events,
        ).compile()
        teammate_graph = ReActGraph(
            teammate_model,
            tools=registry.invokers(),
            checkpointer=InMemorySaver(),
            operations=teammate_operations,
            archive=InMemoryArchiveRecorder(),
            catalog=catalog,
            events=events,
        ).compile()
        runtime_service = RuntimeApplication(
            replace(
                Settings.from_env(),
                internal_jwt_secret=SECRET,
            )
        )
        runtime_service._orchestrator = RunOrchestrator(
            main_graph, events, operations=main_operations, archive=InMemoryArchiveRecorder()
        )
        runtime_service._teammates = TeammateRunCoordinator(
            RunOrchestrator(
                teammate_graph,
                events,
                operations=teammate_operations,
                archive=InMemoryArchiveRecorder(),
            )
        )
        runtime = LiveHttpService(runtime_service.app, lifespan="off")
        await runtime.start()
        settings.AGENT_RUNTIME_URL = runtime.base_url
        consumer = EventConsumer(
            redis_url=redis_url, group=f"team-board-e2e-{task_id}", claim_idle_ms=0
        )

        durable_key = SessionEventStream.durable_key(task_id)
        csrf = httpx.AsyncClient(base_url=cp.base_url, follow_redirects=True)
        try:
            response = await csrf.get("/api/auth/me")
            token = csrf.cookies.get("csrftoken")
            response = await csrf.post(
                "/api/auth/login",
                json={"username": member.username, "password": "secret"},
                headers={"X-CSRFToken": token},
            )
            assert response.status_code == 200, response.text
            token = csrf.cookies.get("csrftoken")
            response = await csrf.post(
                f"/api/sessions/{task_id}/messages",
                json={"content": "请创建后台协作者并等待结论"},
                headers={"Idempotency-Key": "e2e-user-1", "X-CSRFToken": token},
            )
            assert response.status_code == 202, response.text

            for _ in range(100):
                await sync_to_async(
                    DispatchTeammateRuns(
                        DjangoTeammateDispatcher(), HttpAgentRuntimeGateway()
                    ).execute
                )()
                await sync_to_async(consumer.poll_once, thread_sensitive=True)(block_ms=1)
                await sync_to_async(
                    DispatchTaskEvents(DjangoEventRepository(), HttpAgentRuntimeGateway()).execute
                )(task_id)
                board_response = await csrf.get(f"/api/sessions/{task_id}/team-board")
                assert board_response.status_code == 200, board_response.text
                board = board_response.json()["tasks"]
                if len(board) == 3 and all(task["status"] == "completed" for task in board):
                    break
                await asyncio.sleep(0.05)
            summary = {
                task["title"]: (task["status"], task["result"], task["version"])
                for task in board
            }
            assert len(board) == 3, summary
            members = await sync_to_async(
                lambda: list(
                    Teammate.objects.using("session")
                    .filter(task_id=task_id)
                    .values("actor_id", "status", "run_id", "error")
                )
            )()
            assert all(task["status"] == "completed" for task in board), (summary, members)
            assert concurrency.max_active >= 2, "prerequisite runs never overlapped"

            board_response = await csrf.get(f"/api/sessions/{task_id}/team-board")
            assert board_response.status_code == 200
            assert len(board_response.json()["messages"]) == 1
            assert board_response.json()["messages"][0]["content"] == "乙发给甲的直接消息"
            for _ in range(40):
                await asyncio.sleep(0.05)
                await sync_to_async(consumer.poll_once, thread_sensitive=True)(block_ms=1)

                texts = await sync_to_async(
                    lambda: list(
                        Message.objects.using("session")
                        .filter(session_id=task_id, role="assistant")
                        .values_list("content", flat=True)
                    )
                )()
                if any("主助手最终汇总" in str(content) for content in texts):
                    break
            assert any("主助手最终汇总" in str(content) for content in texts), texts
        finally:
            replay_key = SessionEventStream.key(task_id)
            await sync_to_async(consumer.redis_client.delete)(replay_key, durable_key)
            await sync_to_async(consumer.redis_client.zrem)(
                SessionEventStream.registry_key(), replay_key
            )
            await sync_to_async(consumer.redis_client.zrem)(
                SessionEventStream.durable_registry_key(), durable_key
            )
            await csrf.aclose()
            await runtime_service._teammate_runs.aclose()
            await runtime_service._runs.aclose()
            settings.INTERNAL_JWT_SECRET = original_jwt_secret
            settings.AGENT_RUNTIME_URL = original_runtime_url
            await events.close()
            redis_client.flushdb()
            redis_client.close()
            await runtime.stop()
            await mcp.stop()
            await cp.stop()
