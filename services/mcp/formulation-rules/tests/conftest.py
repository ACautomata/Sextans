from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator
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
TEST_DB = f"test_sextans_mcp_formulation_{os.getpid()}"
ADMIN_DSN = "host=127.0.0.1 port=5432 dbname=postgres user=postgres password=postgres"
TEST_DATABASE_URL = f"postgresql://postgres:postgres@127.0.0.1:5432/{TEST_DB}"
TEST_JWT_SECRET = "test-internal-jwt-secret-for-formulation-rules"

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")
TENANT_B = UUID("0190f000-0000-7000-8000-0000000000a2")
USER_ID = UUID("0190f000-0000-7000-8000-0000000000b1")


class DatabaseHarness:
    """Creates one throwaway PostgreSQL database per test session and migrates it."""

    def __init__(self) -> None:
        self._name = TEST_DB
        self._url = TEST_DATABASE_URL

    def create(self) -> None:
        with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self._name}" WITH (FORCE)')
            conn.execute(f'CREATE DATABASE "{self._name}"')
        os.environ["FORMULATION_DATABASE_URL"] = self._url
        config = Config(str(SERVICE_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(SERVICE_ROOT / "migrations"))
        command.upgrade(config, "head")

    def drop(self) -> None:
        with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self._name}" WITH (FORCE)')

    def truncate(self) -> None:
        with psycopg.connect(self._dsn(), autocommit=True) as conn:
            conn.execute(
                
                    "TRUNCATE TABLE mcp_formulation.publication, "
                    "mcp_formulation.rule, mcp_formulation.formulation"
                
            )

    def _dsn(self) -> str:
        return (
            f"host=127.0.0.1 port=5432 dbname={self._name} "
            "user=postgres password=postgres options='-c search_path=mcp_formulation'"
        )


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    harness = DatabaseHarness()
    harness.create()
    yield TEST_DATABASE_URL
    harness.drop()


@pytest.fixture
def clean_database(database_url: str) -> Iterator[None]:
    harness = DatabaseHarness()
    harness.truncate()
    yield
    harness.truncate()


@pytest.fixture
async def repository(database_url: str, clean_database: None) -> AsyncIterator:
    from formulation.adapter.db.postgres import PostgresFormulationRepository

    repo = await PostgresFormulationRepository.connect(
        "host=127.0.0.1 port=5432 dbname="
        f"{TEST_DB} user=postgres password=postgres options='-c search_path=mcp_formulation'"
    )
    yield repo
    await repo.close()


class LiveServer:
    """Runs a Starlette app on an ephemeral localhost port for real HTTP protocol tests."""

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
    from formulation.config import Settings
    from formulation.main import FormulationApplication

    settings = Settings(
        database_url=TEST_DATABASE_URL,
        internal_jwt_secret=TEST_JWT_SECRET,
        required_scope="mcp:formulation",
    )
    application = FormulationApplication(settings, repository=repository)
    server = LiveServer(application.app)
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
    scope: str = "mcp:formulation",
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
