from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import psycopg
import pytest
import uvicorn
from alembic import command
from alembic.config import Config

os.environ.setdefault("INTERNAL_JWT_SECRET", "test-internal-jwt-secret")
os.environ.setdefault("ALLOW_DEV_DEFAULTS", "true")

SERVICE_ROOT = Path(__file__).resolve().parents[1]
TEST_DB = f"test_sextans_mcp_properties_{os.getpid()}"
ADMIN_DSN = "host=127.0.0.1 port=5432 dbname=postgres user=postgres password=postgres"
TEST_DATABASE_URL = f"postgresql://postgres:postgres@127.0.0.1:5432/{TEST_DB}"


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


@pytest.fixture(scope="session")
def database_url():
    harness = DatabaseHarness()
    harness.create()
    yield TEST_DATABASE_URL
    harness.drop()


@pytest.fixture
def clean_database(database_url):
    DatabaseHarness().truncate()


@pytest.fixture
async def repository(database_url, clean_database):
    from properties.adapter.db.postgres import PostgresPublicationRepository

    repo = await PostgresPublicationRepository.connect(TEST_DATABASE_URL)
    yield repo
    await repo.close()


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


@pytest.fixture
async def mcp_server(repository) -> AsyncIterator[LiveServer]:
    from properties.config import Settings
    from properties.main import PropertiesApplication

    settings = Settings(
        internal_jwt_secret=TEST_JWT_SECRET,
        required_scope="mcp:properties",
    )
    server = LiveServer(PropertiesApplication(settings, repository=repository).app)
    await server.start()
    yield server
    await server.stop()


@asynccontextmanager
async def _open_client(base_url: str, token: str | None):
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    transport = StreamableHttpTransport(f"{base_url}/mcp", headers=headers)
    async with Client(transport) as client:
        yield client


def _issue_token(
    tenant_id: UUID = TENANT_A,
    *,
    scope: str = "mcp:properties",
    secret: str = TEST_JWT_SECRET,
    ttl_seconds: int = 60,
) -> str:
    from sextans_common import InternalToken

    return InternalToken.issue(
        secret=secret,
        tenant_id=str(tenant_id),
        user_id=str(USER_ID),
        request_id="req-test",
        scope=scope,
        ttl_seconds=ttl_seconds,
    )


@pytest.fixture
def issue_token():
    return _issue_token


@pytest.fixture
def open_client():
    return _open_client
