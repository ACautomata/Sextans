from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from adapter.events.consumer import EventConsumer
from asgiref.sync import sync_to_async
from django.conf import settings
from langchain_core.messages import AIMessage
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
async def test_multi_service_teammate_completion_wakes_serial_main_run() -> None:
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
    events = RedisEventWriter(settings.REDIS_URL, ttl_seconds=300)
    main_operations = InMemoryOperationStore()
    teammate_operations = InMemoryOperationStore()
    main_model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "create_teammate",
                        "args": {
                            "name": "独立调查员",
                            "task": "形成独立结论",
                            "tools": [],
                            "context_refs": [],
                            "budget": {"max_tool_calls": 2, "timeout_seconds": 30},
                        },
                        "id": "create-teammate-call",
                    }
                ],
            ),
            AIMessage(content="主助手已收到：协作者独立结论"),
        ]
    )
    teammate_model = ScriptedToolModel(turns=[AIMessage(content="协作者独立结论")])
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
    consumer = EventConsumer(redis_url=settings.REDIS_URL, claim_idle_ms=0)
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
        run_id = response.json()["run_id"]

        for _ in range(20):
            await asyncio.sleep(0.05)
            await sync_to_async(consumer.poll_once, thread_sensitive=True)(block_ms=1)
            waiting = await sync_to_async(Session.objects.using("session").get)(id=task_id)
            if waiting.run_state == "waiting":
                break
        assert waiting.run_state == "waiting", waiting.run_state
        assert await main_graph.aget_state({"configurable": {"thread_id": str(task_id)}})

        for _ in range(100):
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
            from adapter.db.session.models import Teammate

            teammate = await sync_to_async(Teammate.objects.using("session").get)(task_id=task_id)
            if teammate.status == "completed":
                break
        assert teammate.status == "completed", (teammate.status, teammate.error)
        assert teammate.result == "协作者独立结论"
        assert teammate.actor_id.startswith("teammate:")
        assert teammate.run_id != run_id

        for _ in range(100):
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
            if any("主助手已收到" in str(content) for content in texts):
                break
        assert any("主助手已收到：协作者独立结论" in str(content) for content in texts), texts
        main_snapshot = await main_graph.aget_state({"configurable": {"thread_id": str(task_id)}})
        teammate_snapshot = await teammate_graph.aget_state(
            {"configurable": {"thread_id": f"teammate:{teammate.id}"}}
        )
        assert main_snapshot.values["actor_kind"] == "main_assistant"
        assert teammate_snapshot.values["actor_kind"] == "teammate"
        assert main_snapshot.values["session_id"] == teammate_snapshot.values["session_id"]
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
        await csrf.aclose()
        await runtime_app._teammate_runs.aclose()
        await runtime_app._runs.aclose()
        settings.INTERNAL_JWT_SECRET = original_jwt_secret
        settings.AGENT_RUNTIME_URL = original_runtime_url
        await events.close()
        await runtime.stop()
        await mcp.stop()
        await cp.stop()
