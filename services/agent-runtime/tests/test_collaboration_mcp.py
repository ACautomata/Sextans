from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import uvicorn
from adapter.db.session.models import Session
from asgiref.sync import sync_to_async
from collaboration.config import Settings
from collaboration.main import CollaborationApplication
from config.asgi import application as control_plane
from django.conf import settings as django_settings
from runtime.app.mcp import McpServerConfig, McpToolClient
from runtime.app.tools import ToolContext

SECRET = "test-internal-jwt-secret"


class LiveHttpService:
    def __init__(self, app, *, lifespan: str = "on") -> None:
        self.app = app
        self.lifespan = lifespan
        self.base_url = ""
        self.server = None
        self.task = None

    async def start(self) -> None:
        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=0, log_level="warning", lifespan=self.lifespan
        )
        self.server = uvicorn.Server(config)
        self.task = asyncio.create_task(self.server.serve())
        for _ in range(500):
            if self.server.started:
                break
            await asyncio.sleep(0.01)
        if not self.server.started:
            raise RuntimeError("HTTP service did not start")
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        self.server.should_exit = True
        await self.task

class TestCollaborationMcp:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    async def test_real_collaboration_mcp_creates_through_control_plane_without_nested_run(
        self,
    ) -> None:

        django_settings.INTERNAL_JWT_SECRET = SECRET
        task_id = uuid4()
        tenant_id = uuid4()
        user_id = uuid4()
        await sync_to_async(Session.objects.using("session").create, thread_sensitive=True)(
            id=task_id,
            tenant_id=tenant_id,
            user_id=user_id,
            kind="research_task",
            status="active",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        cp = LiveHttpService(control_plane, lifespan="off")
        await cp.start()
        mcp = LiveHttpService(
            CollaborationApplication(
                Settings(
                    internal_jwt_secret=SECRET,
                    control_plane_url=cp.base_url,
                )
            ).app
        )
        await mcp.start()
        try:
            client = McpToolClient(
                McpServerConfig(
                    name="collaboration",
                    url=f"{mcp.base_url}/mcp",
                    scope="mcp:collaboration",
                    max_retries=0,
                ),
                SECRET,
            )
            assert "create_teammate" in {tool.name for tool in await client.list_tools()}
            context = ToolContext(
                tenant_id=str(tenant_id),
                user_id=str(user_id),
                session_id=str(task_id),
                request_id="main-request",
                tool_call_id="create-call",
                role="member",
                allowed_tools=("search_compounds",),
            )
            args = {
                "name": "调查员",
                "task": "独立调查",
                "tools": ["search_compounds"],
                "context_refs": [],
                "idempotency_key": "main-request:create-call",
                "budget": {"max_tool_calls": 2, "timeout_seconds": 30},
            }
            created = await client.call_tool("create_teammate", args, context)
            assert created["ok"] is True, created
            assert created["pending"] is True
            assert created["teammate"]["status"] == "created"
            duplicate = await client.call_tool("create_teammate", args, context)
            assert duplicate["teammate"]["id"] == created["teammate"]["id"]

            teammate_context = ToolContext(
                tenant_id=str(tenant_id),
                user_id=str(user_id),
                session_id=str(task_id),
                request_id="teammate-request",
                tool_call_id="recursive-call",
                role="member",
                actor_kind="teammate",
                actor_id=created["teammate"]["actor_id"],
            )
            denied = await client.call_tool("create_teammate", args, teammate_context)
            assert denied["ok"] is False
            assert denied["error"]["code"] == "FORBIDDEN"
        finally:
            await mcp.stop()
            await cp.stop()
