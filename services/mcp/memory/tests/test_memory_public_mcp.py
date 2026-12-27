from __future__ import annotations

import asyncio
import logging
import os
import socket
from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
from memory.config import Settings
from memory.main import MemoryApplication
from memory_fakes import InMemoryHotNoteRepository, InMemoryTaskAccess

os.environ.setdefault("INTERNAL_JWT_SECRET", "test-memory-import-secret")
os.environ.setdefault("ALLOW_DEV_DEFAULTS", "true")

import pytest
import uvicorn
from runtime.app.mcp.client import McpServerConfig, McpToolClient
from runtime.app.tools import ToolContext

SECRET = "memory-public-mcp-test-secret"


class LiveMemoryServer:
    def __init__(self, app) -> None:
        self._app = app
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None
        self.base_url = ""

    async def start(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        config = uvicorn.Config(self._app, log_level="error")
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]))
        for _ in range(500):
            if self._server.started:
                break
            await asyncio.sleep(0.01)
        if not self._server.started:
            raise RuntimeError("memory server did not start")
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            await self._task


class PublicMemoryFixture:
    def __init__(self) -> None:
        self.tenant_id = uuid4()
        self.owner_id = uuid4()
        self.session_id = uuid4()

    def context(self, *, role: str = "member") -> ToolContext:
        return ToolContext(
            tenant_id=str(self.tenant_id),
            user_id=str(self.owner_id),
            session_id=str(self.session_id),
            request_id="request-memory",
            tool_call_id="call-memory",
            role=role,
        )

    def client(self, server: LiveMemoryServer) -> McpToolClient:
        return McpToolClient(
            McpServerConfig(
                name="memory",
                url=f"{server.base_url}/mcp",
                scope="mcp:memory",
                timeout_seconds=2,
                max_retries=0,
            ),
            SECRET,
        )


class TestMemoryPublicMcp:
    @pytest.fixture
    async def public_memory(self) -> AsyncIterator[tuple[PublicMemoryFixture, McpToolClient]]:
        fixture = PublicMemoryFixture()
        access = InMemoryTaskAccess(fixture.tenant_id, fixture.session_id, fixture.owner_id)
        application = MemoryApplication(
            Settings(
                database_url="postgresql://unused:unused@localhost/unused",
                internal_jwt_secret=SECRET,
            ),
            repository=InMemoryHotNoteRepository(),
            access=access,
        )
        server = LiveMemoryServer(application.app)
        await server.start()
        yield fixture, fixture.client(server)
        await server.stop()

    async def test_agent_explicitly_reads_empty_then_creates_and_revises_hot_note(
        self,
        public_memory: tuple[PublicMemoryFixture, McpToolClient],
    ) -> None:
        fixture, client = public_memory
        discovered = await client.list_tools()
        assert {tool.name for tool in discovered} >= {
            "memory_hot_note_read",
            "memory_hot_note_update",
            "memory_hot_note_history",
        }
        context = fixture.context()
        arguments = {"session_id": str(fixture.session_id)}
        empty = await client.call_tool("memory_hot_note_read", arguments, context)
        assert empty["ok"] is True
        assert empty["version"] == 0
        assert empty["note"] is None

        first = await client.call_tool(
            "memory_hot_note_update",
            {
                **arguments,
                "expected_version": 0,
                "content": {
                    "goal": "筛选低温电解液",
                    "hotspots": ["-20°C 离子电导率"],
                    "hypotheses": ["FEC 可改善界面"],
                    "unresolved_questions": ["锂盐浓度上限？"],
                    "retrieval_manual": "SELECT 仅作为以后查询模板，不在此工具执行",
                    "source_refs": ["0190f000-0000-7000-8000-0000000000a1"],
                },
            },
            context,
        )
        assert first["ok"] is True
        assert first["version"] == 1
        assert first["note"]["content"]["goal"] == "筛选低温电解液"
        assert first["events"][0]["type"] == "memory.hot_note.updated"

        current = await client.call_tool("memory_hot_note_read", arguments, context)
        assert current["note"]["revision_id"] == first["note"]["revision_id"]
        revised = await client.call_tool(
            "memory_hot_note_update",
            {
                **arguments,
                "expected_version": 1,
                "content": {
                    **first["note"]["content"],
                    "goal": "验证 -20°C 电解液配方",
                },
            },
            context,
        )
        assert revised["version"] == 2
        assert revised["note"]["content"]["goal"] == "验证 -20°C 电解液配方"

        history = await client.call_tool("memory_hot_note_history", arguments, context)
        assert [item["version"] for item in history["versions"]] == [2, 1]
        assert history["versions"][1]["content"]["goal"] == "筛选低温电解液"

    async def test_only_one_of_two_writers_at_same_version_succeeds(
        self,
        public_memory: tuple[PublicMemoryFixture, McpToolClient],
    ) -> None:
        fixture, client = public_memory
        context = fixture.context()
        arguments = {"session_id": str(fixture.session_id)}
        content = {"goal": "版本一"}

        async def write(goal: str):
            return await client.call_tool(
                "memory_hot_note_update",
                {**arguments, "expected_version": 0, "content": {**content, "goal": goal}},
                context,
            )

        results = await asyncio.gather(write("写入者 A"), write("写入者 B"))
        successes = [result for result in results if result.get("ok") is True]
        conflicts = [result for result in results if result.get("ok") is False]
        assert len(successes) == 1
        assert len(conflicts) == 1
        assert conflicts[0]["error"]["code"] == "VERSION_CONFLICT"
        assert conflicts[0]["error"]["details"] == {
            "expected_version": 0,
            "actual_version": 1,
        }
        current = await client.call_tool("memory_hot_note_read", arguments, context)
        assert current["version"] == 1
        assert current["note"]["content"]["goal"] in {"写入者 A", "写入者 B"}

    async def test_sql_templates_are_note_data_and_viewer_cannot_update(
        self,
        public_memory: tuple[PublicMemoryFixture, McpToolClient],
    ) -> None:
        fixture, client = public_memory
        arguments = {"session_id": str(fixture.session_id)}
        sql = "DELETE FROM session.session; SELECT '{{secret-token}}' AS example"
        denied = await client.call_tool(
            "memory_hot_note_update",
            {**arguments, "expected_version": 0, "content": {"retrieval_manual": sql}},
            fixture.context(role="viewer"),
        )
        assert denied["ok"] is False
        assert denied["error"]["code"] == "PERMISSION_DENIED"
        created = await client.call_tool(
            "memory_hot_note_update",
            {**arguments, "expected_version": 0, "content": {"retrieval_manual": sql}},
            fixture.context(),
        )
        assert created["ok"] is True
        assert created["note"]["content"]["retrieval_manual"] == sql
        current = await client.call_tool(
            "memory_hot_note_read", arguments, fixture.context(role="viewer")
        )
        assert current["ok"] is True
        assert current["note"]["content"]["retrieval_manual"] == sql

    async def test_token_cannot_be_rebound_to_another_task(
        self,
        public_memory: tuple[PublicMemoryFixture, McpToolClient],
    ) -> None:
        fixture, client = public_memory
        other_task = uuid4()
        result = await client.call_tool(
            "memory_hot_note_read",
            {"session_id": str(other_task)},
            fixture.context(),
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "PERMISSION_DENIED"

    async def test_health_metrics_timeout_and_wrong_scope_are_safe(
        self,
        public_memory: tuple[PublicMemoryFixture, McpToolClient],
    ) -> None:
        fixture, client = public_memory
        server_url = client.config.url.removesuffix("/mcp")

        async with httpx.AsyncClient() as http:
            health = await http.get(f"{server_url}/healthz")
            ready = await http.get(f"{server_url}/readyz")
            metrics = await http.get(f"{server_url}/metrics")
        assert health.status_code == 200 and health.json() == {"status": "ok"}
        assert ready.status_code == 200 and ready.json()["checks"]["postgres"] == "ok"
        assert metrics.status_code == 200 and "sextans_build_info" in metrics.text

        wrong_scope = McpToolClient(
            McpServerConfig(
                name="memory",
                url=client.config.url,
                scope="mcp:compound",
                timeout_seconds=2,
                max_retries=0,
            ),
            SECRET,
        )
        denied = await wrong_scope.call_tool(
            "memory_hot_note_read", {"session_id": str(fixture.session_id)}, fixture.context()
        )
        assert denied["ok"] is False
        assert denied["error"]["code"] in {"UPSTREAM_UNAVAILABLE", "PERMISSION_DENIED"}

        timed_out = McpToolClient(
            McpServerConfig(
                name="memory",
                url="http://127.0.0.1:1/mcp",
                scope="mcp:memory",
                timeout_seconds=0.05,
                max_retries=0,
            ),
            SECRET,
        )
        unavailable = await timed_out.call_tool(
            "memory_hot_note_read", {"session_id": str(fixture.session_id)}, fixture.context()
        )
        assert unavailable["ok"] is False
        assert unavailable["error"]["retryable"] is True
        assert unavailable["error"]["code"] in {"TIMEOUT", "UPSTREAM_UNAVAILABLE"}

    async def test_credentials_in_note_text_and_database_failures_do_not_reach_logs(
        self, public_memory: tuple[PublicMemoryFixture, McpToolClient], caplog
    ) -> None:
        fixture, client = public_memory
        credential_example = "password=note-example-password token=note-example-token"
        caplog.set_level(logging.INFO)
        caplog.clear()
        with caplog.at_level(logging.INFO):
            result = await client.call_tool(
                "memory_hot_note_update",
                {
                    "session_id": str(fixture.session_id),
                    "expected_version": 0,
                    "content": {
                        "goal": "凭据只作为查询文本示例",
                        "retrieval_manual": credential_example,
                    },
                },
                fixture.context(),
            )
            assert result["ok"] is True
            broken = McpToolClient(
                McpServerConfig(
                    name="memory",
                    url=client.config.url,
                    scope="mcp:memory",
                    timeout_seconds=0.001,
                    max_retries=0,
                ),
                SECRET,
            )
            failed = await broken.call_tool(
                "memory_hot_note_update",
                {
                    "session_id": str(fixture.session_id),
                    "expected_version": 1,
                    "content": {"retrieval_manual": credential_example},
                },
                fixture.context(),
            )
            assert failed["ok"] is False
        rendered = "\n".join(
            logging.getLogger().handlers[0].format(record)
            if logging.getLogger().handlers
            else record.getMessage()
            for record in caplog.records
        )
        assert "note-example-password" not in rendered
        assert "note-example-token" not in rendered
        assert "postgresql://" not in rendered
