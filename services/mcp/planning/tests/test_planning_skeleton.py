from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from planning.config import Settings
from planning.main import PlanningApplication
from sextans.common import InternalToken

SERVICE_ROOT = Path(__file__).resolve().parents[1]
SECRET = "planning-skeleton-test-secret-0123456789abcdef"


class LiveAppServer:
    def __init__(self, app) -> None:
        self._app = app
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None
        self.base_url = ""

    async def start(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        config = uvicorn.Config(self._app, log_level="error", lifespan="on")
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]))
        for _ in range(500):
            if self._server.started:
                break
            await asyncio.sleep(0.01)
        if not self._server.started:
            raise RuntimeError("planning skeleton server did not start")
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            await self._task


class TemporaryPostgresDatabase:
    def __init__(self) -> None:
        self.name = f"test_sextans_planning_skel_{os.getpid()}_{uuid4().hex[:8]}"
        self.host = os.environ.get("POSTGRES_HOST", "127.0.0.1")
        self.port = os.environ.get("POSTGRES_PORT", "5432")
        self.user = os.environ.get("POSTGRES_USER", "postgres")
        self.password = os.environ.get("POSTGRES_PASSWORD", "postgres")

    def admin_dsn(self) -> str:
        return (
            f"host={self.host} port={self.port} dbname=postgres "
            f"user={self.user} password={self.password} connect_timeout=3"
        )

    def url(self) -> str:
        return f"postgresql://{self.user}:{self.password}@{self.host}:{self.port}/{self.name}"

    def create(self) -> None:
        try:
            with psycopg.connect(self.admin_dsn(), autocommit=True) as conn:
                conn.execute(f'CREATE DATABASE "{self.name}"')
        except psycopg.OperationalError as exc:
            pytest.skip(f"local PostgreSQL unavailable for migration test: {exc}")

    def drop(self) -> None:
        with psycopg.connect(self.admin_dsn(), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')


class TestPlanningSettings:
    def test_defaults_and_scope_and_port_overrides(self) -> None:
        settings = Settings.from_env({"INTERNAL_JWT_SECRET": SECRET})
        assert settings.required_scope == "mcp:planning"
        assert settings.port == 8015
        assert "mcp_planning" in settings.database_url
        assert settings.internal_jwt_secret == SECRET

        custom = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": SECRET,
                "MCP_PLANNING_SCOPE": "mcp:custom",
                "PORT": "18015",
            }
        )
        assert custom.required_scope == "mcp:custom"
        assert custom.port == 18015

    def test_missing_secret_requires_explicit_dev_defaults(self) -> None:
        with pytest.raises(RuntimeError):
            Settings.from_env({"ALLOW_DEV_DEFAULTS": "false"})
        with pytest.raises(RuntimeError):
            Settings.from_env({})
        assert Settings.from_env({"ALLOW_DEV_DEFAULTS": "true"}).internal_jwt_secret == (
            "dev-internal-jwt-secret"
        )


class TestPlanningHttpSkeleton:
    @pytest.fixture
    async def server(self, monkeypatch) -> AsyncIterator[LiveAppServer]:
        monkeypatch.setenv("SERVICE_NAME", "planning")
        settings = Settings(
            database_url="postgresql://mcp_planning:unused@127.0.0.1:5432/unused",
            internal_jwt_secret=SECRET,
            required_scope="mcp:planning",
        )
        live = LiveAppServer(PlanningApplication(settings).app)
        await live.start()
        yield live
        await live.stop()

    def token(self, scope: str = "mcp:planning") -> str:
        return InternalToken.issue(
            secret=SECRET,
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            request_id="req-planning-skeleton",
            scope=scope,
        )

    async def test_healthz_readyz_and_metrics_are_public(self, server: LiveAppServer) -> None:
        async with httpx.AsyncClient(base_url=server.base_url, timeout=5.0) as client:
            health = await client.get("/healthz")
            ready = await client.get("/readyz")
            metrics = await client.get("/metrics")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert ready.status_code == 200
        assert ready.json()["status"] == "ok"
        assert metrics.status_code == 200
        assert "sextans_build_info" in metrics.text
        assert 'service="planning"' in metrics.text

    @pytest.mark.parametrize(
        "token",
        [None, "garbage"],
    )
    async def test_mcp_rejects_missing_or_malformed_token(
        self, server: LiveAppServer, token: str | None
    ) -> None:
        headers = {"Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(
                f"{server.base_url}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "probe", "version": "0"},
                    },
                },
                headers=headers,
            )
        assert response.status_code == 401

    async def test_mcp_rejects_numerics_scope_and_wrong_secret(self, server: LiveAppServer) -> None:
        tokens = [self.token("mcp:numerics")]
        tokens.append(
            InternalToken.issue(
                secret="wrong-secret-0123456789abcdef012345",
                tenant_id=str(uuid4()),
                user_id=str(uuid4()),
                request_id="req-bad",
                scope="mcp:planning",
            )
        )
        for token in tokens:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.post(
                    f"{server.base_url}/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {"name": "probe", "version": "0"},
                        },
                    },
                    headers={
                        "Accept": "application/json, text/event-stream",
                        "Authorization": f"Bearer {token}",
                    },
                )
            assert response.status_code == 401

    async def test_correct_scope_opens_streamable_http_session(
        self, server: LiveAppServer
    ) -> None:
        transport = StreamableHttpTransport(
            f"{server.base_url}/mcp",
            headers={"Authorization": f"Bearer {self.token('mcp:planning')}"},
        )
        async with Client(transport) as client:
            tools = await client.list_tools()
        assert isinstance(tools, list)


class TestPlanningAlembicMigration:
    @pytest.fixture
    def database(self) -> Iterator[TemporaryPostgresDatabase]:
        database = TemporaryPostgresDatabase()
        database.create()
        yield database
        database.drop()

    def alembic(
        self, database: TemporaryPostgresDatabase, *args: str
    ) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "DATABASE_URL": database.url(),
            "PLANNING_DATABASE_URL": database.url(),
            "INTERNAL_JWT_SECRET": SECRET,
        }
        return subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=SERVICE_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_upgrade_and_downgrade_touch_only_mcp_planning_schema(
        self, database: TemporaryPostgresDatabase
    ) -> None:
        upgraded = self.alembic(database, "upgrade", "head")
        assert upgraded.returncode == 0, upgraded.stderr
        with psycopg.connect(database.url()) as conn:
            versions = conn.execute(
                "SELECT version_num FROM mcp_planning.alembic_version"
            ).fetchall()
            public_tables = conn.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"
            ).fetchone()[0]
            business_schemas = conn.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname IN ('session', 'identity')"
            ).fetchone()[0]
        assert versions == [("0001_planning_schema",)]
        assert public_tables == 0
        assert business_schemas == 0

        downgraded = self.alembic(database, "downgrade", "base")
        assert downgraded.returncode == 0, downgraded.stderr
        with psycopg.connect(database.url()) as conn:
            remaining = conn.execute(
                "SELECT count(*) FROM mcp_planning.alembic_version"
            ).fetchone()[0]
        assert remaining == 0
