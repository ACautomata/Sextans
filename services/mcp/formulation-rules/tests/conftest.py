from __future__ import annotations

import os

os.environ.setdefault("INTERNAL_JWT_SECRET", "test-internal-jwt-secret")
os.environ.setdefault("ALLOW_DEV_DEFAULTS", "true")

import asyncio  # noqa: E402
from collections.abc import AsyncIterator, Iterator  # noqa: E402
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
from formulation.adapter.db.postgres import PostgresFormulationRepository  # noqa: E402
from formulation.config import Settings  # noqa: E402
from formulation.main import FormulationApplication  # noqa: E402
from sextans.common import InternalToken  # noqa: E402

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


class FormulationTestFixtures:
    """Shared pytest fixtures and helpers for formulation-rules service tests."""

    @pytest.fixture(scope="session")
    @classmethod
    def database_url(cls) -> Iterator[str]:
        harness = DatabaseHarness()
        harness.create()
        yield TEST_DATABASE_URL
        harness.drop()

    @pytest.fixture
    def clean_database(self, database_url: str) -> Iterator[None]:
        harness = DatabaseHarness()
        harness.truncate()
        yield
        harness.truncate()

    @pytest.fixture
    async def repository(self, database_url: str, clean_database: None) -> AsyncIterator:
        repo = await PostgresFormulationRepository.connect(
            "host=127.0.0.1 port=5432 dbname="
            f"{TEST_DB} user=postgres password=postgres options='-c search_path=mcp_formulation'"
        )
        yield repo
        await repo.close()

    @pytest.fixture
    async def mcp_server(self, repository) -> AsyncIterator[LiveServer]:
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
    async def _open_client(self, base_url: str, token: str | None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        transport = StreamableHttpTransport(f"{base_url}/mcp", headers=headers)
        async with Client(transport) as client:
            yield client

    def _issue_token(
        self,
        tenant_id: UUID = TENANT_A,
        *,
        scope: str = "mcp:formulation",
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


_test_fixtures = FormulationTestFixtures()
database_url = _test_fixtures.database_url
clean_database = _test_fixtures.clean_database
repository = _test_fixtures.repository
mcp_server = _test_fixtures.mcp_server
issue_token = _test_fixtures.issue_token
open_client = _test_fixtures.open_client
