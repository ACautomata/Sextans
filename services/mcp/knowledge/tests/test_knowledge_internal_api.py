from __future__ import annotations

import base64
from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest
from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.adapter.storage.memory import InMemoryObjectStore
from knowledge.application.knowledge.chunker import Chunker
from knowledge.application.knowledge.model import Corpus
from knowledge.application.knowledge.retriever import RetrievalEngine, RetrievalOptions
from knowledge.application.knowledge.use_case import SearchKnowledge
from knowledge.config import RetrievalSettings, ServerSettings, Settings
from knowledge.main import KnowledgeApplication
from knowledge.worker.ingest_worker import IngestWorker
from knowledge_support import (
    TENANT_A,
    TENANT_B,
    TEST_DATABASE_URL,
    TEST_JWT_SECRET,
    USER_ID,
    ScriptedRewriter,
)
from sextans.common import InternalToken, Uuid7
from sextans.contracts import CorpusVisibility, SourceType

INGEST_SCOPE = "knowledge:ingest"

MARKDOWN_REPORT = (
    "# 磷酸锰铁锂正极材料中试报告\n\n"
    "## 1 背景\n\n"
    "磷酸锰铁锂正极材料在高温循环下的锰溶出问题需要系统评估。\n\n"
    "## 2 结论\n\n"
    "通过表面包覆与电解液添加剂复配，磷酸锰铁锂的循环寿命显著提升。\n"
)


class TestKnowledgeInternalApi:
    @pytest.fixture
    async def internal_api(self, repository, embedder):
        store = InMemoryObjectStore()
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
            object_store=store,
            parser_registry=KnowledgeParserRegistry.create(),
        )
        transport = httpx.ASGITransport(app=application.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://knowledge"
        ) as client:
            yield client, store

    def token(
        self,
        tenant_id=TENANT_A,
        *,
        scope: str = INGEST_SCOPE,
        secret: str = TEST_JWT_SECRET,
    ) -> str:
        return InternalToken.issue(
            secret=secret,
            tenant_id=str(tenant_id),
            user_id=str(USER_ID),
            request_id="req-ingest",
            scope=scope,
        )

    def headers(self, **kwargs) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token(**kwargs)}"}

    def encode(self, data: bytes) -> str:
        return base64.b64encode(data).decode("ascii")

    def payload(
        self,
        *,
        corpus: dict,
        documents: list[dict],
    ) -> dict:
        return {"corpus": corpus, "documents": documents}

    def document_payload(
        self, filename: str, content: str, *, title: str | None = None, metadata: dict | None = None
    ) -> dict:
        body: dict = {"filename": filename, "content_base64": self.encode(content.encode("utf-8"))}
        if title is not None:
            body["title"] = title
        if metadata is not None:
            body["metadata"] = metadata
        return body

    async def test_internal_endpoints_require_ingest_scope_and_tenant_token(self, internal_api):
        client, _ = internal_api
        missing = await client.get("/internal/corpora")
        assert missing.status_code == 401
        assert missing.json()["code"] == "UNAUTHENTICATED"

        wrong_scope = await client.get(
            "/internal/corpora", headers=self.headers(scope="mcp:knowledge")
        )
        assert wrong_scope.status_code == 401

        wrong_secret = await client.get(
            "/internal/corpora", headers=self.headers(secret="not-the-secret")
        )
        assert wrong_secret.status_code == 401

        accepted = await client.get("/internal/corpora", headers=self.headers())
        assert accepted.status_code == 200
        assert accepted.json() == {"corpora": []}

    async def test_upload_registers_pending_document_worker_indexes_and_reviewer_can_retrieve(
        self, internal_api, repository, embedder
    ):
        client, store = internal_api
        created = await client.post(
            "/internal/documents",
            headers=self.headers(),
            json=self.payload(
                corpus={
                    "name": "中试报告库",
                    "visibility": "restricted",
                    "allowed_roles": ["member"],
                },
                documents=[
                    self.document_payload("mnt-report.md", MARKDOWN_REPORT, title="中试报告")
                ],
            ),
        )
        assert created.status_code == 200
        body = created.json()
        assert body["corpus"]["name"] == "中试报告库"
        assert body["corpus"]["source_type"] == "internal_report"
        assert body["corpus"]["visibility"] == "restricted"
        assert body["corpus"]["allowed_roles"] == ["member"]
        assert body["documents"] == [
            {
                "document_id": body["documents"][0]["document_id"],
                "title": "中试报告",
                "filename": "mnt-report.md",
                "status": "pending",
                "reason": None,
                "version": 1,
            }
        ]

        pending = await client.get("/internal/documents", headers=self.headers())
        assert pending.status_code == 400
        listing = await client.get(
            f"/internal/documents?corpus_id={body['corpus']['corpus_id']}",
            headers=self.headers(),
        )
        assert listing.status_code == 200
        documents = listing.json()["documents"]
        assert [(item["filename"], item["status"], item["error"]) for item in documents] == [
            ("mnt-report.md", "pending", None)
        ]

        worker = IngestWorker(
            repository, store, KnowledgeParserRegistry.create(), Chunker(), embedder
        )
        assert await worker.process_once() == 1

        indexed = await client.get(
            f"/internal/documents?corpus_id={body['corpus']['corpus_id']}",
            headers=self.headers(),
        )
        assert indexed.json()["documents"][0]["status"] == "indexed"

        engine = RetrievalEngine(
            repository, embedder, options=RetrievalOptions(fallback_enabled=False)
        )
        visible = await SearchKnowledge(repository, engine).execute(
            TENANT_A, "member", "磷酸锰铁锂正极材料"
        )
        assert {card.title for card in visible.passages} == {"中试报告"}
        hidden = await SearchKnowledge(repository, engine).execute(
            TENANT_A, "viewer", "磷酸锰铁锂正极材料"
        )
        assert hidden.passages == []
        other_tenant = await SearchKnowledge(repository, engine).execute(
            TENANT_B, "member", "磷酸锰铁锂正极材料"
        )
        assert other_tenant.passages == []

    async def test_upload_into_existing_corpus_keeps_its_source_type(
        self, internal_api, repository
    ):
        client, _ = internal_api
        now = datetime.now(UTC)
        await repository.create_corpus(
            Corpus(
                id=Uuid7.new(),
                tenant_id=TENANT_A,
                name="既有文献库",
                source_type=SourceType.LITERATURE,
                visibility=CorpusVisibility.TENANT,
                allowed_roles=(),
                document_count=0,
                created_at=now,
                updated_at=now,
            )
        )
        stored = await repository.find_corpus_by_name(TENANT_A, "既有文献库")
        assert stored is not None
        response = await client.post(
            "/internal/documents",
            headers=self.headers(),
            json=self.payload(
                corpus={"corpus_id": str(stored.id)},
                documents=[self.document_payload("literature.md", MARKDOWN_REPORT)],
            ),
        )
        listed = await client.get("/internal/corpora", headers=self.headers())
        assert response.status_code == 200
        assert response.json()["corpus"]["corpus_id"] == str(stored.id)
        assert response.json()["corpus"]["source_type"] == "literature"
        assert response.json()["documents"][0]["title"] == "literature"
        assert listed.json()["corpora"] == [
            {
                "corpus_id": str(stored.id),
                "name": "既有文献库",
                "source_type": "literature",
                "visibility": "tenant",
                "allowed_roles": [],
                "document_count": 0,
            }
        ]

    async def test_worker_failure_is_recorded_with_reason_in_document_listing(
        self, internal_api, repository, embedder
    ):
        client, store = internal_api
        created = await client.post(
            "/internal/documents",
            headers=self.headers(),
            json=self.payload(
                corpus={"name": "故障报告", "visibility": "tenant", "allowed_roles": []},
                documents=[
                    {
                        "filename": "broken.pdf",
                        "content_base64": self.encode(b"not a real pdf"),
                    }
                ],
            ),
        )
        corpus_id = created.json()["corpus"]["corpus_id"]
        worker = IngestWorker(
            repository, store, KnowledgeParserRegistry.create(), Chunker(), embedder
        )
        assert await worker.process_once() == 1
        listing = await client.get(
            f"/internal/documents?corpus_id={corpus_id}", headers=self.headers()
        )
        document = listing.json()["documents"][0]
        assert document["filename"] == "broken.pdf"
        assert document["status"] == "failed"
        assert isinstance(document["error"], str) and document["error"]

    async def test_upload_rejects_unsupported_format_and_unknown_corpus(self, internal_api):
        client, _ = internal_api
        unsupported = await client.post(
            "/internal/documents",
            headers=self.headers(),
            json=self.payload(
                corpus={"name": "新库", "visibility": "tenant", "allowed_roles": []},
                documents=[self.document_payload("notes.txt", "纯文本")],
            ),
        )
        unknown = await client.post(
            "/internal/documents",
            headers=self.headers(),
            json=self.payload(
                corpus={"corpus_id": str(UUID("0190f000-0000-7000-8000-0000000000ff"))},
                documents=[self.document_payload("report.md", MARKDOWN_REPORT)],
            ),
        )
        corpora = await client.get("/internal/corpora", headers=self.headers())
        assert unsupported.status_code == 400
        assert unsupported.json()["code"] == "INVALID_INPUT"
        assert "不支持的文档格式" in unsupported.json()["message"]
        assert corpora.json() == {"corpora": []}
        assert unknown.status_code == 404
        assert unknown.json()["code"] == "NOT_FOUND"

    async def test_duplicate_upload_is_skipped(self, internal_api):
        client, _ = internal_api
        body = self.payload(
            corpus={"name": "内部报告库", "visibility": "tenant", "allowed_roles": []},
            documents=[self.document_payload("report.md", MARKDOWN_REPORT, title="报告")],
        )
        first = await client.post("/internal/documents", headers=self.headers(), json=body)
        second = await client.post("/internal/documents", headers=self.headers(), json=body)
        assert first.json()["documents"][0]["status"] == "pending"
        assert second.status_code == 200
        assert second.json()["documents"][0]["status"] == "skipped"
        assert second.json()["documents"][0]["reason"] == "duplicate"
        assert second.json()["documents"][0]["document_id"] == first.json()["documents"][0][
            "document_id"
        ]


    async def test_uploaded_document_keeps_archive_provenance_metadata(
        self, internal_api, repository
    ):
        client, _ = internal_api
        created = await client.post(
            "/internal/documents",
            headers=self.headers(),
            json=self.payload(
                corpus={"name": "内部报告库", "visibility": "tenant", "allowed_roles": []},
                documents=[
                    self.document_payload(
                        "report.md",
                        MARKDOWN_REPORT,
                        title="中试报告",
                        metadata={
                            "archive_filename": "bundle.zip",
                            "archive_path": "docs/report.md",
                        },
                    )
                ],
            ),
        )
        assert created.status_code == 200
        document_id = UUID(created.json()["documents"][0]["document_id"])
        stored = await repository.get_document(TENANT_A, document_id)
        assert stored is not None
        assert stored.metadata["archive_filename"] == "bundle.zip"
        assert stored.metadata["archive_path"] == "docs/report.md"
        assert stored.metadata["filename"] == "report.md"
