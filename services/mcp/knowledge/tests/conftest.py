from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from knowledge.adapter.db.postgres import PostgresKnowledgeRepository
from knowledge.config import RetrievalSettings, ServerSettings, Settings
from knowledge.main import KnowledgeApplication
from knowledge_support import (
    ADMIN_DSN,
    TENANT_A,
    TENANT_B,
    TEST_CONNINFO,
    TEST_DATABASE_URL,
    TEST_DB,
    TEST_JWT_SECRET,
    USER_ID,
    ScriptedRewriter,
    ScriptedTokenEmbedder,
)
from sextans.common import InternalToken

os.environ.setdefault("INTERNAL_JWT_SECRET", "test-internal-jwt-secret")
os.environ.setdefault("ALLOW_DEV_DEFAULTS", "true")
os.environ.setdefault("LLM_PROVIDER", "scripted")

SERVICE_ROOT = Path(__file__).resolve().parents[1]


class DatabaseHarness:
    """Creates one throwaway PostgreSQL database per test session and migrates it."""

    def __init__(self) -> None:
        self._name = TEST_DB
        self._url = TEST_DATABASE_URL

    def create(self) -> None:
        with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self._name}" WITH (FORCE)')
            conn.execute(f'CREATE DATABASE "{self._name}"')
        os.environ["KNOWLEDGE_DATABASE_URL"] = self._url
        config = Config(str(SERVICE_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(SERVICE_ROOT / "migrations"))
        command.upgrade(config, "head")

    def drop(self) -> None:
        with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self._name}" WITH (FORCE)')

    def truncate(self) -> None:
        with psycopg.connect(TEST_CONNINFO, autocommit=True) as conn:
            conn.execute(
                "TRUNCATE TABLE mcp_knowledge.retrieval_log, mcp_knowledge.chunk, "
                "mcp_knowledge.document, mcp_knowledge.corpus CASCADE"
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


class KnowledgeTestFixtures:
    """Pytest fixtures and protocol helpers shared by the knowledge MCP tests."""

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
        repo = await PostgresKnowledgeRepository.connect(TEST_CONNINFO)
        yield repo
        await repo.close()

    @pytest.fixture
    def embedder(self) -> ScriptedTokenEmbedder:
        return ScriptedTokenEmbedder()

    @pytest.fixture
    async def mcp_server(self, repository, embedder) -> AsyncIterator[LiveServer]:
        settings = Settings(
            database_url=TEST_DATABASE_URL,
            internal_jwt_secret=TEST_JWT_SECRET,
            llm=Settings.from_env().llm,
            server=ServerSettings(required_scope="mcp:knowledge"),
            retrieval=RetrievalSettings(fallback_enabled=False),
        )
        application = KnowledgeApplication(
            settings,
            repository=repository,
            embedder=embedder,
            rewriter=ScriptedRewriter([]),
        )
        server = LiveServer(application.app)
        await server.start()
        yield server
        await server.stop()

    @pytest.fixture
    def make_mcp_server(self, repository, embedder):
        @asynccontextmanager
        async def _make(*, rewriter=None, retrieval=None, llm_provider=None):
            settings = Settings(
                database_url=TEST_DATABASE_URL,
                internal_jwt_secret=TEST_JWT_SECRET,
                llm=Settings.from_env().llm,
                server=ServerSettings(required_scope="mcp:knowledge"),
                retrieval=retrieval or RetrievalSettings(),
            )
            application = KnowledgeApplication(
                settings,
                repository=repository,
                embedder=embedder,
                rewriter=rewriter,
                llm_provider=llm_provider,
            )
            server = LiveServer(application.app)
            await server.start()
            try:
                yield server
            finally:
                await server.stop()

        return _make

    @asynccontextmanager
    async def _open_client(self, base_url: str, token: str | None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        transport = StreamableHttpTransport(f"{base_url}/mcp", headers=headers)
        async with Client(transport) as client:
            yield client

    def _issue_token(
        self,
        tenant_id=TENANT_A,
        *,
        role: str | None = "member",
        scope: str = "mcp:knowledge",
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
            role=role,
        )

    @pytest.fixture
    def issue_token(self):
        return self._issue_token

    @pytest.fixture
    def open_client(self):
        return self._open_client


_fixtures = KnowledgeTestFixtures()
database_url = _fixtures.database_url
clean_database = _fixtures.clean_database
repository = _fixtures.repository
embedder = _fixtures.embedder
mcp_server = _fixtures.mcp_server
make_mcp_server = _fixtures.make_mcp_server
issue_token = _fixtures.issue_token
open_client = _fixtures.open_client


__all__ = ["TENANT_A", "TENANT_B", "ScriptedRewriter", "ScriptedTokenEmbedder"]
