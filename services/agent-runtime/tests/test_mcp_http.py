from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
import uvicorn
from compound.config import Settings as CompoundSettings
from compound.main import CompoundLibraryApplication
from knowledge.application.knowledge.model import (
    Chunk,
    Corpus,
    Document,
    Locator,
    RetrievedChunk,
)
from knowledge.config import RetrievalSettings, ServerSettings
from knowledge.config import Settings as KnowledgeSettings
from knowledge.main import KnowledgeApplication
from runtime.app.main import RuntimeApplication
from runtime.app.mcp.client import McpServerConfig, McpToolClient
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.tools import ToolContext
from sextans.contracts import CompoundFilters, CompoundRecord, CorpusVisibility, SourceType

SECRET = "test-internal-jwt-secret-for-runtime-mcp"
TENANT_A = "0190f000-0000-7000-8000-0000000000a1"
TENANT_B = "0190f000-0000-7000-8000-0000000000a2"


@dataclass(frozen=True)
class FakeCompound:
    id: UUID
    tenant_id: UUID
    name: str
    cas_number: str | None
    smiles: str | None
    molecular_formula: str | None
    molecular_weight: float | None
    properties: dict[str, Any]
    source: str | None
    created_at: datetime

    def match_score(self, query: str) -> int:
        return 50 if query in self.name else 0

    def satisfies(self, filters: CompoundFilters | None) -> bool:
        return True

    def to_record(self):
        return CompoundRecord(
            compound_id=str(self.id),
            name=self.name,
            cas_number=self.cas_number,
            smiles=self.smiles,
            molecular_formula=self.molecular_formula,
            molecular_weight=self.molecular_weight,
            properties=self.properties,
            source=self.source,
        )


class InMemoryCompoundRepository:
    def __init__(self) -> None:
        self.rows = [
            FakeCompound(
                id=UUID("0190f000-0000-7000-8000-0000000000c1"),
                tenant_id=UUID(TENANT_A),
                name="1,3-丙烷磺酸内酯",
                cas_number="1120-71-4",
                smiles="O=S1(=O)CCCO1",
                molecular_formula="C3H6O3S",
                molecular_weight=122.14,
                properties={"homo_ev": -6.8},
                source="seed",
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ]

    async def search(self, tenant_id: UUID, criteria) -> list[FakeCompound]:
        return [row for row in self.rows if row.tenant_id == tenant_id]

    async def get(self, tenant_id: UUID, compound_id: UUID) -> FakeCompound | None:
        return next(
            (row for row in self.rows if row.tenant_id == tenant_id and row.id == compound_id),
            None,
        )

    async def upsert_many(self, tenant_id: UUID, compounds: Sequence[Any]) -> int:
        return len(compounds)

    async def ping(self) -> bool:
        return True


class LiveServer:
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














class InMemoryKnowledgeRepository:
    def __init__(self) -> None:
        self.corpus = Corpus(
            id=UUID("0190f000-0000-7000-8000-0000000000e1"),
            tenant_id=UUID(TENANT_A),
            name="内部规范",
            source_type=SourceType.INTERNAL_REPORT,
            visibility=CorpusVisibility.RESTRICTED,
            allowed_roles=("admin",),
            document_count=1,
        )
        document = Document(
            id=UUID("0190f000-0000-7000-8000-0000000000d1"),
            tenant_id=UUID(TENANT_A),
            corpus_id=self.corpus.id,
            title="电解液配方内部规范",
            authors="研发中心",
            year=2024,
            identifier="SOP-EL-001",
            source_url=None,
            object_key=None,
            file_hash="hash",
            status="indexed",
            version=1,
        )
        chunk = Chunk(
            id=UUID("0190f000-0000-7000-8000-0000000000f1"),
            tenant_id=UUID(TENANT_A),
            document_id=document.id,
            corpus_id=self.corpus.id,
            chunk_index=0,
            content="成膜添加剂总添加量控制在 3–8 wt%。",
            locator=Locator(section="3.2 成膜添加剂"),
            token_count=12,
        )
        self.retrieved = [
            RetrievedChunk(
                chunk=chunk,
                document=document,
                corpus=self.corpus,
                vector_rank=1,
                lexical_rank=1,
            )
        ]
        self.logs: list[Any] = []

    async def list_corpora(self, tenant_id, role):
        if self.corpus.tenant_id == tenant_id and self.corpus.visible_to(role):
            return [self.corpus]
        return []

    async def search(
        self, tenant_id, role, criteria, query_embedding, candidate_limit, min_similarity=0.0
    ):
        return [
            row
            for row in self.retrieved
            if row.chunk.tenant_id == tenant_id and row.corpus.visible_to(role)
        ]

    async def get_passage(self, tenant_id, role, passage_id):
        for row in self.retrieved:
            if (
                row.chunk.id == passage_id
                and row.chunk.tenant_id == tenant_id
                and row.corpus.visible_to(role)
            ):
                return row
        return None

    async def record_retrieval(self, entry) -> None:
        self.logs.append(entry)


class ConstantEmbedder:
    model_name = "scripted-test"

    async def embed(self, texts):
        return [tuple([1.0] + [0.0] * 1023) for _ in texts]


class TestMcpHttp:
    @pytest.fixture
    async def compound_server(self) -> AsyncIterator[LiveServer]:
        settings = CompoundSettings(
            database_url="postgresql://unused:unused@localhost:5432/unused",
            internal_jwt_secret=SECRET,
            required_scope="mcp:compound",
        )
        application = CompoundLibraryApplication(settings, repository=InMemoryCompoundRepository())
        server = LiveServer(application.app)
        await server.start()
        yield server
        await server.stop()

    def make_client(
        self, url: str, *, max_retries: int = 0, timeout_seconds: float = 5.0
    ) -> McpToolClient:
        server = McpServerConfig(
            name="compound",
            url=url,
            scope="mcp:compound",
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            retry_backoff_seconds=0.0,
        )
        return McpToolClient(server, SECRET)

    def context(self, tenant_id: str = TENANT_A) -> ToolContext:
        return ToolContext(
            tenant_id=tenant_id,
            user_id="0190f000-0000-7000-8000-0000000000b1",
            session_id="0190f000-0000-7000-8000-0000000000d1",
            request_id="req-http",
            tool_call_id="call-http",
        )

    async def test_runtime_client_discovers_and_calls_real_compound_mcp_over_http(self, 
        compound_server: LiveServer,
    ) -> None:
        client = self.make_client(f"{compound_server.base_url}/mcp")
        tools = await client.list_tools()
        assert {"search_compounds", "get_compound", "import_compounds"} <= {
            tool.name for tool in tools
        }

        payload = await client.call_tool("search_compounds", {"query": "丙烷"}, self.context())
        assert payload["ok"] is True
        assert payload["items"][0]["name"] == "1,3-丙烷磺酸内酯"
        assert payload["items"][0]["cas_number"] == "1120-71-4"

        other_tenant = await client.call_tool(
            "search_compounds", {"query": "丙烷"}, self.context(TENANT_B)
        )
        assert other_tenant["ok"] is True
        assert other_tenant["items"] == []

        missing = await client.call_tool(
            "get_compound", {"compound_id": "0190f000-0000-7000-8000-00000000ffff"}, self.context()
        )
        assert missing["ok"] is False
        assert missing["error"]["code"] == "NOT_FOUND"

    async def test_runtime_client_reports_upstream_unavailable_when_server_is_down(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            closed_port = probe.getsockname()[1]
        client = self.make_client(
            f"http://127.0.0.1:{closed_port}/mcp", max_retries=0, timeout_seconds=3.0
        )
        payload = await client.call_tool("search_compounds", {"query": "丙烷"}, self.context())
        assert payload["ok"] is False
        assert payload["error"]["code"] in {"TIMEOUT", "UPSTREAM_UNAVAILABLE"}
        assert payload["error"]["retryable"] is True

    def test_agent_runtime_application_builds_compound_mcp_registry_from_settings(
        self, monkeypatch
    ) -> None:
        monkeypatch.setenv("MCP_COMPOUND_URL", "http://compound-library:8002/mcp")
        monkeypatch.setenv("MCP_KNOWLEDGE_URL", "http://knowledge:8003/mcp")
        application = RuntimeApplication()
        registry = application.build_mcp_registry(ToolCatalog.default())
        assert {"compound", "properties", "knowledge"} <= set(registry.server_names)

    @pytest.fixture
    async def knowledge_server(self) -> AsyncIterator[LiveServer]:
        settings = KnowledgeSettings(
            database_url="postgresql://unused:unused@localhost:5432/unused",
            internal_jwt_secret=SECRET,
            llm=KnowledgeSettings.from_env().llm,
            server=ServerSettings(required_scope="mcp:knowledge"),
            retrieval=RetrievalSettings(fallback_enabled=False),
        )
        application = KnowledgeApplication(
            settings,
            repository=InMemoryKnowledgeRepository(),
            embedder=ConstantEmbedder(),
            rewriter=None,
        )
        server = LiveServer(application.app)
        await server.start()
        yield server
        await server.stop()

    async def test_runtime_client_discovers_and_calls_real_knowledge_mcp_with_role_claim(self, 
        knowledge_server: LiveServer,
    ) -> None:
        client = McpToolClient(
            McpServerConfig(
                name="knowledge",
                url=f"{knowledge_server.base_url}/mcp",
                scope="mcp:knowledge",
                timeout_seconds=5.0,
                max_retries=0,
            ),
            SECRET,
        )
        tools = await client.list_tools()
        assert {"list_corpora", "search_knowledge", "fetch_passage"} <= {
            tool.name for tool in tools
        }

        admin = ToolContext(
            tenant_id=TENANT_A,
            user_id="0190f000-0000-7000-8000-0000000000b1",
            session_id="0190f000-0000-7000-8000-0000000000d1",
            request_id="req-knowledge",
            tool_call_id="call-knowledge",
            role="admin",
        )
        allowed = await client.call_tool("search_knowledge", {"query": "成膜添加剂"}, admin)
        assert allowed["ok"] is True
        assert allowed["passages"][0]["identifier"] == "SOP-EL-001"
        assert allowed["passages"][0]["locator"]["section"] == "3.2 成膜添加剂"

        member = ToolContext(
            tenant_id=TENANT_A,
            user_id="0190f000-0000-7000-8000-0000000000b2",
            session_id="0190f000-0000-7000-8000-0000000000d1",
            request_id="req-knowledge",
            tool_call_id="call-knowledge",
            role="member",
        )
        denied = await client.call_tool("search_knowledge", {"query": "成膜添加剂"}, member)
        assert denied["ok"] is True
        assert denied["passages"] == []
