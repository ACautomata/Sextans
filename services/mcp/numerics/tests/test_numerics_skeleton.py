from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from numerics.config import Settings
from numerics.main import NumericsApplication
from numerics.worker import WorkerHealthApplication
from numerics.worker import app as worker_app
from sextans.common import InternalToken

SERVICE_ROOT = Path(__file__).resolve().parents[1]
SECRET = "numerics-skeleton-test-secret-0123456789abcdef"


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
            raise RuntimeError("numerics skeleton server did not start")
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            await self._task


class TemporaryPostgresDatabase:
    def __init__(self, name_prefix: str) -> None:
        self.name = f"{name_prefix}_{os.getpid()}_{uuid4().hex[:8]}"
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


class TestNumericsSettings:
    def test_defaults_and_scope_and_port_overrides(self) -> None:
        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": SECRET,
                "MCP_NUMERICS_SCOPE": "mcp:numerics",
            }
        )
        assert settings.required_scope == "mcp:numerics"
        assert settings.port == 8014
        assert settings.database_url.endswith("/sextans_mcp_numerics")
        assert settings.internal_jwt_secret == SECRET

        custom = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": SECRET,
                "MCP_NUMERICS_SCOPE": "mcp:custom",
                "PORT": "18014",
            }
        )
        assert custom.required_scope == "mcp:custom"
        assert custom.port == 18014

    def test_missing_secret_requires_explicit_dev_defaults(self) -> None:
        with pytest.raises(RuntimeError):
            Settings.from_env({"ALLOW_DEV_DEFAULTS": "false"})
        with pytest.raises(RuntimeError):
            Settings.from_env({})
        dev = Settings.from_env({"ALLOW_DEV_DEFAULTS": "true"})
        assert dev.internal_jwt_secret == "dev-internal-jwt-secret"


class TestNumericsHttpSkeleton:
    @pytest.fixture
    async def server(self, monkeypatch) -> AsyncIterator[LiveAppServer]:
        monkeypatch.setenv("SERVICE_NAME", "numerics")
        settings = Settings(
            database_url="postgresql://mcp_numerics:unused@127.0.0.1:5432/unused",
            internal_jwt_secret=SECRET,
            required_scope="mcp:numerics",
        )
        live = LiveAppServer(NumericsApplication(settings).app)
        await live.start()
        yield live
        await live.stop()

    def token(self, scope: str = "mcp:numerics", secret: str = SECRET) -> str:
        return InternalToken.issue(
            secret=secret,
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            request_id="req-numerics-skeleton",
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
        assert 'service="numerics"' in metrics.text

    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"Authorization": "Bearer not-a-jwt"},
        ],
    )
    async def test_mcp_rejects_missing_or_malformed_token(
        self, server: LiveAppServer, headers: dict[str, str]
    ) -> None:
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
                headers={"Accept": "application/json, text/event-stream", **headers},
            )
        assert response.status_code == 401

    @pytest.mark.parametrize(
        "bad_token_kwargs",
        [
            {"scope": "mcp:planning"},
            {"scope": "mcp:compound"},
            {"scope": "mcp:numerics", "secret": "wrong-secret-0123456789abcdef012345"},
            {"scope": "mcp:numerics", "ttl_seconds": -10},
        ],
    )
    async def test_mcp_rejects_wrong_scope_or_invalid_jwt(
        self, server: LiveAppServer, bad_token_kwargs: dict
    ) -> None:
        token = InternalToken.issue(
            secret=bad_token_kwargs.get("secret", SECRET),
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            request_id="req-bad",
            scope=bad_token_kwargs["scope"],
            ttl_seconds=bad_token_kwargs.get("ttl_seconds", 60),
        )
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
            headers={"Authorization": f"Bearer {self.token('mcp:numerics')}"},
        )
        async with Client(transport) as client:
            tools = await client.list_tools()
        assert isinstance(tools, list)


class TestSolverWorkerHealthSkeleton:
    def test_worker_module_exports_health_app_without_secrets(self) -> None:
        assert worker_app is not None

    async def test_worker_health_endpoint_has_no_jwt_and_no_mcp_route(self) -> None:
        live = LiveAppServer(WorkerHealthApplication().app)
        await live.start()
        try:
            async with httpx.AsyncClient(base_url=live.base_url, timeout=5.0) as client:
                health = await client.get("/healthz")
                mcp_get = await client.get("/mcp")
                metrics = await client.get("/metrics")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"
            assert mcp_get.status_code == 404
            assert metrics.status_code == 404
        finally:
            await live.stop()

    def test_worker_serves_health_on_ephemeral_port_in_clean_env(self) -> None:
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(SERVICE_ROOT / "src"),
            "PORT": "8016",
            "SERVICE_NAME": "solver-worker",
        }
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "numerics.worker:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=str(SERVICE_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            with httpx.Client(timeout=0.5) as client:
                for _ in range(100):
                    if process.poll() is not None:
                        out, err = process.communicate(timeout=5)
                        raise AssertionError(f"worker exited early: {out.decode()} {err.decode()}")
                    try:
                        response = client.get(f"http://127.0.0.1:{port}/healthz")
                    except httpx.TransportError:
                        time.sleep(0.05)
                        continue
                    if response.status_code == 200:
                        break
                    time.sleep(0.05)
                else:
                    raise AssertionError("worker healthz did not become ready")
            assert response.json()["status"] == "ok"
        finally:
            process.terminate()
            process.wait(timeout=10)


class TestNumericsAlembicMigration:
    @pytest.fixture
    def database(self) -> Iterator[TemporaryPostgresDatabase]:
        database = TemporaryPostgresDatabase("test_sextans_numerics_skel")
        database.create()
        yield database
        database.drop()

    def alembic(
        self, database: TemporaryPostgresDatabase, *args: str
    ) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "DATABASE_URL": database.url(),
            "NUMERICS_DATABASE_URL": database.url(),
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

    def test_upgrade_and_downgrade_touch_only_public_schema(
        self, database: TemporaryPostgresDatabase
    ) -> None:
        upgraded = self.alembic(database, "upgrade", "head")
        assert upgraded.returncode == 0, upgraded.stderr
        with psycopg.connect(database.url()) as conn:
            versions = conn.execute("SELECT version_num FROM alembic_version").fetchall()
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
            schemas = {
                row[0]
                for row in conn.execute(
                    "SELECT nspname FROM pg_namespace "
                    "WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'"
                ).fetchall()
            }
        assert versions == [("0002_numerical_run",)]
        assert tables == {"alembic_version", "numerical_run"}
        assert schemas == {"public"}

        downgraded = self.alembic(database, "downgrade", "base")
        assert downgraded.returncode == 0, downgraded.stderr
        with psycopg.connect(database.url()) as conn:
            remaining = conn.execute(
                "SELECT count(*) FROM alembic_version"
            ).fetchone()[0]
            run_table = conn.execute("SELECT to_regclass('public.numerical_run')").fetchone()[0]
        assert remaining == 0
        assert run_table is None
