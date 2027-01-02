from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import psycopg
from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.adapter.storage.memory import InMemoryObjectStore
from knowledge.application.knowledge.chunker import Chunker
from knowledge.application.knowledge.ingest import (
    CorpusSpec,
    DocumentMetadata,
    IngestDocument,
)
from knowledge.application.knowledge.model import SearchCriteria
from knowledge.application.knowledge.retriever import RetrievalEngine, RetrievalOptions
from knowledge.application.knowledge.use_case import SearchKnowledge
from knowledge_support import TEST_CONNINFO
from sextans.contracts import CorpusVisibility, SourceType

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")
TENANT_B = UUID("0190f000-0000-7000-8000-0000000000a2")

MARKDOWN = """# 成膜添加剂研究

## 2 成膜机理

碳酸亚乙烯酯（VC）在正极表面优先氧化并形成致密的正极电解质界面膜，从而抑制电解液持续分解。

氟代碳酸乙烯酯（FEC）在石墨负极表面形成富含 LiF 的 SEI 膜，改善低温循环性能。
"""


class TestKnowledgeRepository:
    async def ingest_markdown(
        self,
        repository,
        embedder,
        tmp_path: Path,
        *,
        tenant_id: UUID = TENANT_A,
        corpus: CorpusSpec | None = None,
        filename: str = "doc.md",
        content: str = MARKDOWN,
        metadata: DocumentMetadata | None = None,
        process_now: bool = True,
    ):
        path = tmp_path / filename
        path.write_text(content, encoding="utf-8")
        store = InMemoryObjectStore()
        result = await IngestDocument(
            repository, store, KnowledgeParserRegistry.create(), Chunker(), embedder
        ).execute(
            tenant_id,
            corpus or CorpusSpec(name="电解液文献库", source_type=SourceType.LITERATURE),
            path,
            metadata,
            process_now=process_now,
        )
        return result, store

    async def test_migration_creates_tables_indexes_and_vector_extension(self, repository) -> None:
        assert await repository.ping() is True
        with psycopg.connect(TEST_CONNINFO, autocommit=True) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
            assert {"corpus", "document", "chunk", "retrieval_log"} <= tables
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
                ).fetchall()
            }
            assert "chunk_tsv_idx" in indexes
            assert "chunk_embedding_hnsw_idx" in indexes
            assert "chunk_tenant_corpus_idx" in indexes
            hnsw = conn.execute(
                "SELECT indexdef FROM pg_indexes WHERE indexname = 'chunk_embedding_hnsw_idx'"
            ).fetchone()[0]
            assert "USING hnsw" in hnsw
            assert "vector_cosine_ops" in hnsw
            assert "m='16'" in hnsw or "m=16" in hnsw
            assert "ef_construction='64'" in hnsw or "ef_construction=64" in hnsw
            gist = conn.execute(
                "SELECT indexdef FROM pg_indexes WHERE indexname = 'chunk_tsv_idx'"
            ).fetchone()[0]
            assert "USING gin" in gist
            extensions = {
                row[0] for row in conn.execute("SELECT extname FROM pg_extension").fetchall()
            }
            assert "vector" in extensions
            schemas = {
                row[0]
                for row in conn.execute(
                    "SELECT nspname FROM pg_namespace "
                    "WHERE nspname NOT LIKE 'pg\\_%' AND nspname <> 'information_schema'"
                ).fetchall()
            }
            assert "mcp_knowledge" not in schemas

    async def test_ingest_persists_corpus_document_chunks_and_counts(
        self, repository, embedder, tmp_path
    ) -> None:
        result, store = await self.ingest_markdown(
            repository,
            embedder,
            tmp_path,
            metadata=DocumentMetadata(
                title="成膜添加剂研究", authors="张伟", year=2023, identifier="10.1/x"
            ),
        )
        assert result.status == "indexed"
        assert result.chunks >= 1
        corpora = await repository.list_corpora(TENANT_A, "member")
        assert len(corpora) == 1
        assert corpora[0].name == "电解液文献库"
        assert corpora[0].document_count == 1
        document = await repository.get_document(TENANT_A, result.document.id)
        assert document is not None and document.status == "indexed"
        assert document.version == 1
        assert any(key.endswith("original.md") for key in store)
        assert any(key.endswith("parsed.json") for key in store)
        assert document.metadata["parsed_object_key"].endswith("parsed.json")

    async def test_tenant_isolation_hides_other_tenants_data(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_markdown(repository, embedder, tmp_path)
        assert await repository.list_corpora(TENANT_B, "member") == []
        criteria = SearchCriteria.from_request("成膜添加剂")
        engine = RetrievalEngine(
            repository, embedder, options=RetrievalOptions(fallback_enabled=False)
        )
        result = await engine.search(TENANT_B, "member", criteria)
        assert result.passages == []

    async def test_corpus_acl_filters_restricted_corpora_by_role(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_markdown(
            repository,
            embedder,
            tmp_path,
            corpus=CorpusSpec(
                name="内部规范",
                source_type=SourceType.INTERNAL_REPORT,
                visibility=CorpusVisibility.RESTRICTED,
                allowed_roles=("admin", "member"),
            ),
        )
        assert [c.name for c in await repository.list_corpora(TENANT_A, "admin")] == ["内部规范"]
        assert [c.name for c in await repository.list_corpora(TENANT_A, "member")] == ["内部规范"]
        assert await repository.list_corpora(TENANT_A, "viewer") == []
        assert await repository.list_corpora(TENANT_A, None) == []

        criteria = SearchCriteria.from_request("成膜添加剂")
        engine = RetrievalEngine(
            repository, embedder, options=RetrievalOptions(fallback_enabled=False)
        )
        allowed = await engine.search(TENANT_A, "member", criteria)
        denied = await engine.search(TENANT_A, "viewer", criteria)
        assert allowed.passages
        assert denied.passages == []

    async def test_hybrid_search_returns_vector_and_lexical_ranks_with_tenant_filter(
        self, repository, embedder, tmp_path
    ) -> None:
        result, _ = await self.ingest_markdown(repository, embedder, tmp_path)
        criteria = SearchCriteria.from_request("碳酸亚乙烯酯 成膜")
        vectors = await embedder.embed([criteria.query])
        candidates = await repository.search(TENANT_A, "member", criteria, vectors[0], 50)
        assert candidates
        assert any(item.lexical_rank is not None for item in candidates)
        assert any(item.vector_rank is not None for item in candidates)
        assert all(item.chunk.tenant_id == TENANT_A for item in candidates)
        assert all(item.document.id == result.document.id for item in candidates)
        foreign = await repository.search(TENANT_B, "member", criteria, vectors[0], 50)
        assert foreign == []

    async def test_filters_by_source_type_year_author_and_identifier(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_markdown(
            repository,
            embedder,
            tmp_path,
            filename="lit.md",
            metadata=DocumentMetadata(
                title="文献A", authors="张伟", year=2023, identifier="10.1/a"
            ),
        )
        await self.ingest_markdown(
            repository,
            embedder,
            tmp_path,
            filename="patent.md",
            corpus=CorpusSpec(name="专利库", source_type=SourceType.PATENT),
            content="# 专利\n\n## 实施例\n\n碳酸亚乙烯酯作为成膜添加剂用于高镍三元电解液。",
            metadata=DocumentMetadata(
                title="专利B", authors="宁德时代", year=2021, identifier="CN123456A"
            ),
        )
        engine = RetrievalEngine(
            repository, embedder, options=RetrievalOptions(fallback_enabled=False)
        )
        patent_only = await engine.search(
            TENANT_A, "member", SearchCriteria.from_request("成膜添加剂", source_types=["patent"])
        )
        assert patent_only.passages
        assert {p.corpus.source_type for p in patent_only.passages} == {SourceType.PATENT}
        by_year = await engine.search(
            TENANT_A,
            "member",
            SearchCriteria.from_request("成膜添加剂", filters={"year_min": 2022}),
        )
        assert {p.document.year for p in by_year.passages} == {2023}
        by_author = await engine.search(
            TENANT_A,
            "member",
            SearchCriteria.from_request("成膜添加剂", filters={"author": "宁德"}),
        )
        assert {p.document.identifier for p in by_author.passages} == {"CN123456A"}
        by_identifier = await engine.search(
            TENANT_A,
            "member",
            SearchCriteria.from_request("成膜添加剂", filters={"identifier": "10.1/a"}),
        )
        assert {p.document.identifier for p in by_identifier.passages} == {"10.1/a"}

    async def test_retrieval_log_records_and_purges_after_retention(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_markdown(repository, embedder, tmp_path)
        engine = RetrievalEngine(
            repository, embedder, options=RetrievalOptions(fallback_enabled=False)
        )

        output = await SearchKnowledge(repository, engine).execute(TENANT_A, "member", "成膜添加剂")
        assert output.passages
        with psycopg.connect(TEST_CONNINFO, autocommit=True) as conn:
            rows = conn.execute(
                "SELECT tenant_id, query, top_k, scores, fallback, duration_ms, created_at "
                "FROM retrieval_log ORDER BY created_at"
            ).fetchall()
        assert len(rows) == 1
        tenant_id, query, top_k, scores, fallback, duration_ms, created_at = rows[0]
        assert tenant_id == TENANT_A
        assert query == "成膜添加剂"
        assert top_k == 8
        assert scores and "passage_id" in scores[0]
        assert fallback is None
        assert duration_ms >= 0
        purged = await repository.purge_retrieval_log(datetime.now(UTC) + timedelta(seconds=1))
        assert purged == 1
        assert await repository.purge_retrieval_log(datetime.now(UTC) - timedelta(days=90)) == 0
