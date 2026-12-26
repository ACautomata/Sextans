from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.adapter.storage.memory import InMemoryObjectStore
from knowledge.application.knowledge.chunker import Chunker
from knowledge.application.knowledge.ingest import (
    CorpusSpec,
    DocumentMetadata,
    IngestDocument,
)
from knowledge.application.knowledge.model import RetrievalLogEntry
from knowledge.worker.ingest_worker import IngestWorker
from sextans.contracts import SourceType

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")

DOCUMENT = """# 成膜添加剂研究

## 2 成膜机理

碳酸亚乙烯酯在正极表面优先氧化形成致密界面膜。
"""


class TestKnowledgeWorker:
    async def test_worker_indexes_pending_documents_and_continues_after_failure(
        self, repository, embedder, tmp_path: Path
    ) -> None:
        store = InMemoryObjectStore()
        ingest = IngestDocument(
            repository, store, KnowledgeParserRegistry.create(), Chunker(), embedder
        )
        corpus = CorpusSpec(name="文献库", source_type=SourceType.LITERATURE)
        good = tmp_path / "good.md"
        good.write_text(DOCUMENT, encoding="utf-8")
        broken = tmp_path / "broken.pdf"
        broken.write_bytes(b"not a pdf")
        first = await ingest.execute(
            TENANT_A, corpus, broken, DocumentMetadata(title="损坏文档"), process_now=False
        )
        second = await ingest.execute(
            TENANT_A, corpus, good, DocumentMetadata(title="成膜添加剂研究"), process_now=False
        )
        worker = IngestWorker(
            repository, store, KnowledgeParserRegistry.create(), Chunker(), embedder
        )
        processed = await worker.process_once()
        assert processed == 2
        broken_doc = await repository.get_document(TENANT_A, first.document.id)
        good_doc = await repository.get_document(TENANT_A, second.document.id)
        assert broken_doc is not None and broken_doc.status == "failed"
        assert good_doc is not None and good_doc.status == "indexed"
        assert (await repository.list_corpora(TENANT_A, "member"))[0].document_count == 1

    async def test_worker_purges_retrieval_logs_older_than_retention(
        self, repository, embedder
    ) -> None:
        now = datetime.now(UTC)
        for offset_days, query in ((120, "过期查询"), (10, "近期查询")):
            await repository.record_retrieval(
                RetrievalLogEntry(
                    id=UUID(int=offset_days),
                    tenant_id=TENANT_A,
                    query=query,
                    filters={},
                    top_k=8,
                    scores=[],
                    fallback=None,
                    duration_ms=5,
                    created_at=now - timedelta(days=offset_days),
                )
            )
        worker = IngestWorker(
            repository,
            InMemoryObjectStore(),
            KnowledgeParserRegistry.create(),
            Chunker(),
            embedder,
            retention_days=90,
        )
        purged = await worker.purge_expired()
        assert purged == 1
        assert await worker.purge_expired() == 0
