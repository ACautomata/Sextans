from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from adapter.events.consumer import EventConsumer
from asgiref.sync import sync_to_async
from django.conf import settings
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime_app.collaboration import TeammateRunCoordinator
from runtime_app.events import RedisEventWriter
from runtime_app.graph import ReActGraph
from runtime_app.llm import ScriptedToolModel
from runtime_app.main import RuntimeApplication
from runtime_app.mcp import McpToolRegistry
from runtime_app.operations import InMemoryOperationStore
from runtime_app.runner import RunOrchestrator
from runtime_app.skills.catalog import ToolCatalog
from sextans_common import SessionEventStream
from test_collaboration_mcp import LiveHttpService

SECRET = "test-internal-jwt-secret"


@pytest.mark.django_db(databases=["default", "session"], transaction=True)
async def test_two_teammates_message_dependency_release_and_main_summary() -> None:
    from adapter.db.collaboration_dispatch import DjangoTeammateDispatcher
    from adapter.db.session.models import Session
    from adapter.runtime.client import HttpAgentRuntimeGateway
    from application.collaboration.dispatch import DispatchTeammateRuns
    from collaboration.config import Settings as CollaborationSettings
    from collaboration.main import CollaborationApplication
    from config.asgi import application as control_plane
    from runtime_app.archive import InMemoryArchiveRecorder
    from testsupport.rbac_fixtures import tenants, users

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
            __import__("runtime_app.mcp", fromlist=["McpToolClient"]).McpToolClient(
                __import__("runtime_app.mcp", fromlist=["McpServerConfig"]).McpServerConfig(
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
    redis = __import__('redis').Redis.from_url(redis_url)
    redis.flushdb()
    events = RedisEventWriter(redis_url, ttl_seconds=300)
    main_operations = InMemoryOperationStore()
    teammate_operations = InMemoryOperationStore()

    class TeamScenarioModel(ScriptedToolModel):
        def _turn_for(self, messages):
            import json

            last_human = max(
                (i for i, m in enumerate(messages) if isinstance(m, HumanMessage)), default=0
            )
            current = messages[last_human:]
            tools = [json.loads(m.content) for m in current if isinstance(m, ToolMessage)]
            teammates = [
                item["teammate"] for item in tools if isinstance(item, dict) and "teammate" in item
            ]
            text = next((m.content for m in reversed(messages) if isinstance(m, HumanMessage)), "")
            if "甲调查" in text or "乙调查" in text or "汇总调查" in text:
                if "汇总调查" in text:
                    return AIMessage(content="依赖解除后的最终调查")
                if "乙调查" in text and not any(
                    isinstance(item, dict) and "message" in item for item in tools
                ):
                    recipient = next(
                        item["assignee_actor_id"] for item in tools if item.get("title") == "甲调查"
                    )
                    own = next(item["id"] for item in tools if item.get("title") == "乙调查")
                    return AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "send_team_message",
                                "args": {
                                    "task_id": own,
                                    "recipient_actor_id": recipient,
                                    "content": "乙发给甲的直接消息",
                                },
                                "id": "direct-message",
                            }
                        ],
                    )
                return AIMessage(content="乙调查结论" if "乙调查" in text else "甲调查结论")
            created_tasks = [
                item for item in tools if isinstance(item, dict) and item.get("title") == "乙调查"
            ]
            if len(teammates) < 2 and not created_tasks:
                index = len(teammates)
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "create_teammate",
                            "args": {
                                "name": f"调查员{'甲乙'[index]}",
                                "task": "等待看板任务",
                                "tools": ["send_team_message"],
                                "context_refs": [],
                                "budget": {"max_tool_calls": 5, "timeout_seconds": 30},
                            },
                            "id": f"create-{index}",
                        }
                    ],
                )
            if len(teammates) >= 2 and not created_tasks:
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
            return AIMessage(content="主助手最终汇总：两项调查与直接消息完成")

    main_model = TeamScenarioModel()
    teammate_model = TeamScenarioModel()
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
        tools={},
        checkpointer=InMemorySaver(),
        operations=teammate_operations,
        archive=InMemoryArchiveRecorder(),
        catalog=catalog,
        events=events,
    ).compile()
    runtime_app = RuntimeApplication(
        replace(
            __import__("runtime_app.config", fromlist=["Settings"]).Settings.from_env(),
            internal_jwt_secret=SECRET,
        )
    )
    runtime_app._orchestrator = RunOrchestrator(
        main_graph, events, operations=main_operations, archive=InMemoryArchiveRecorder()
    )
    runtime_app._teammates = TeammateRunCoordinator(
        RunOrchestrator(
            teammate_graph,
            events,
            operations=teammate_operations,
            archive=InMemoryArchiveRecorder(),
        )
    )
    runtime = LiveHttpService(runtime_app.app, lifespan="off")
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

        for _ in range(20):
            await asyncio.sleep(0.05)
            await sync_to_async(consumer.poll_once, thread_sensitive=True)(block_ms=1)
            waiting = await sync_to_async(Session.objects.using("session").get)(id=task_id)
            if waiting.run_state == "waiting":
                break
        assert waiting.run_state == "waiting", waiting.run_state
        assert await main_graph.aget_state({"configurable": {"thread_id": str(task_id)}})

        for _ in range(40):
            await sync_to_async(
                DispatchTeammateRuns(DjangoTeammateDispatcher(), HttpAgentRuntimeGateway()).execute
            )()
            await asyncio.sleep(0.05)
            await sync_to_async(consumer.poll_once, thread_sensitive=True)(block_ms=1)
            events_repo = __import__(
                "adapter.db.event_repository", fromlist=["DjangoEventRepository"]
            ).DjangoEventRepository()
            dispatch_use_case = __import__(
                "application.events.use_case", fromlist=["DispatchTaskEvents"]
            ).DispatchTaskEvents
            await sync_to_async(dispatch_use_case(events_repo, HttpAgentRuntimeGateway()).execute)(
                task_id
            )
            from adapter.db.session.models import TeamTask

            board = await sync_to_async(
                lambda: list(TeamTask.objects.using("session").filter(research_task_id=task_id))
            )()
            if len(board) == 2 and all(task.status == "completed" for task in board):
                break
        if len(board) != 2:
            snapshot = await main_graph.aget_state({"configurable": {"thread_id": str(task_id)}})
            print("MAIN_STATE", [(type(m).__name__, m.content) for m in snapshot.values["messages"][:12]])
            print("TEAMMATE_TASKS", [(t.title, t.assignee_actor_id, t.status, t.error) for t in board])
        assert len(board) == 2
        assert all(task.status == "completed" for task in board), [
            (task.title, task.status, task.error) for task in board
        ]

        board_response = await csrf.get(f"/api/sessions/{task_id}/team-board")
        assert board_response.status_code == 200
        assert len(board_response.json()["messages"]) == 1
        assert board_response.json()["messages"][0]["content"] == "乙发给甲的直接消息"
        for _ in range(40):
            await asyncio.sleep(0.05)
            await sync_to_async(consumer.poll_once, thread_sensitive=True)(block_ms=1)
            from adapter.db.session.models import Message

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
        await events.close()
        redis.flushdb()
        redis.close()
        await runtime.stop()
        await mcp.stop()
        await cp.stop()
