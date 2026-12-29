from __future__ import annotations

import os

os.environ.setdefault("INTERNAL_JWT_SECRET", "test-internal-jwt-secret")
os.environ.setdefault("ALLOW_DEV_DEFAULTS", "true")

import asyncio  # noqa: E402
from collections.abc import AsyncIterator  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
from pathlib import Path  # noqa: E402
from uuid import UUID  # noqa: E402

import psycopg  # noqa: E402
import pytest  # noqa: E402
import uvicorn  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastmcp import Client  # noqa: E402
from fastmcp.client.transports import StreamableHttpTransport  # noqa: E402
from properties.adapter.db.postgres import PostgresPublicationRepository  # noqa: E402
from properties.config import Settings  # noqa: E402
from properties.main import PropertiesApplication  # noqa: E402
from sextans.common import InternalToken  # noqa: E402

SERVICE_ROOT = Path(__file__).resolve().parents[1]
TEST_DB = f"test_sextans_mcp_properties_{os.getpid()}"
POSTGRES_PORT = os.environ.get("POSTGRES_PORT", "5432")
ADMIN_DSN = f"host=127.0.0.1 port={POSTGRES_PORT} dbname=postgres user=postgres password=postgres"
TEST_DATABASE_URL = f"postgresql://postgres:postgres@127.0.0.1:{POSTGRES_PORT}/{TEST_DB}"


class DatabaseHarness:
    def __init__(self) -> None:
        self._name = TEST_DB

    def create(self) -> None:
        with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self._name}" WITH (FORCE)')
            conn.execute(f'CREATE DATABASE "{self._name}"')
        config = Config(str(SERVICE_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(SERVICE_ROOT / "migrations"))
        os.environ["PROPERTIES_DATABASE_URL"] = TEST_DATABASE_URL
        command.upgrade(config, "head")

    def truncate(self) -> None:
        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
            conn.execute("TRUNCATE TABLE mcp_properties.publication")

    def drop(self) -> None:
        with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self._name}" WITH (FORCE)')


TEST_JWT_SECRET = "test-internal-jwt-secret-for-molecule-properties"
TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")
USER_ID = UUID("0190f000-0000-7000-8000-0000000000b1")


class LiveServer:
    """Runs the Starlette app on an ephemeral localhost port for protocol-level tests."""

    def __init__(self, app) -> None:
        self._app = app
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None
        self.base_url = ""

    async def start(self) -> None:
        config = uvicorn.Config(
            self._app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"
        )
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve())
        for _ in range(500):
            if self._server.started:
                break
            await asyncio.sleep(0.01)
        if not self._server.started:
            raise RuntimeError("server did not start")
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            await self._task


class PropertiesTestFixtures:
    """Shared pytest fixtures and helpers for molecule-properties service tests."""

    @pytest.fixture(scope="session")
    @classmethod
    def database_url(cls):
        harness = DatabaseHarness()
        harness.create()
        yield TEST_DATABASE_URL
        harness.drop()

    @pytest.fixture
    def clean_database(self, database_url):
        DatabaseHarness().truncate()

    @pytest.fixture
    async def repository(self, database_url, clean_database):
        repo = await PostgresPublicationRepository.connect(TEST_DATABASE_URL)
        yield repo
        await repo.close()

    @pytest.fixture
    async def mcp_server(self, repository) -> AsyncIterator[LiveServer]:
        settings = Settings(
            internal_jwt_secret=TEST_JWT_SECRET,
            required_scope="mcp:properties",
        )
        server = LiveServer(PropertiesApplication(settings, repository=repository).app)
        await server.start()
        yield server
        await server.stop()

    @asynccontextmanager
    async def _open_client(self, base_url: str, token: str | None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        transport = StreamableHttpTransport(f"{base_url}/mcp", headers=headers)
        async with Client(transport) as client:
            yield client

    def _issue_token(
        self,
        tenant_id: UUID = TENANT_A,
        *,
        scope: str = "mcp:properties",
        secret: str = TEST_JWT_SECRET,
        ttl_seconds: int = 60,
    ) -> str:
        return InternalToken.issue(
            secret=secret,
            tenant_id=str(tenant_id),
            user_id=str(USER_ID),
            request_id="req-test",
            scope=scope,
            ttl_seconds=ttl_seconds,
        )

    @pytest.fixture
    def issue_token(self):
        return self._issue_token

    @pytest.fixture
    def open_client(self):
        return self._open_client


_test_fixtures = PropertiesTestFixtures()
database_url = _test_fixtures.database_url
clean_database = _test_fixtures.clean_database
repository = _test_fixtures.repository
mcp_server = _test_fixtures.mcp_server
issue_token = _test_fixtures.issue_token
open_client = _test_fixtures.open_client
