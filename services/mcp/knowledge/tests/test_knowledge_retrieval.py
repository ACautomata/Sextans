from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.adapter.storage.memory import InMemoryObjectStore
from knowledge.application.knowledge.chunker import Chunker
from knowledge.application.knowledge.ingest import CorpusSpec, DocumentMetadata, IngestDocument
from knowledge.application.knowledge.model import (
    Chunk,
    Corpus,
    Document,
    Locator,
    RetrievedChunk,
    SearchCriteria,
)
from knowledge.application.knowledge.retriever import (
    AGENTIC_SEARCH_FALLBACK,
    RetrievalEngine,
    RetrievalOptions,
    RRFFusion,
)
from knowledge_support import ScriptedRewriter
from sextans.contracts import CorpusVisibility, SourceType

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ENGLISH_DOC = (
    "# SEI Formation\n\n## Mechanism\n\nVinylene carbonate forms a dense solid "
    "electrolyte interphase film on graphite anodes."
)


class ReverseReranker:
    """Reranker double that reverses passage order to prove pluggable reranking."""

    async def rerank(self, query, passages):
        return list(reversed(passages))


class TwoChunkRepository:
    """Repository double that returns two ranked candidates from the first real hit."""

    def __init__(self, inner):
        self._inner = inner

    async def search(
        self, tenant_id, role, criteria, query_embedding, candidate_limit, min_similarity=0.0
    ):
        rows = await self._inner.search(
            tenant_id, role, criteria, query_embedding, candidate_limit, min_similarity
        )
        first = rows[0]
        second = RetrievedChunk(
            chunk=Chunk(
                id=UUID("0190f000-0000-7000-8000-0000000000aa"),
                tenant_id=first.chunk.tenant_id,
                document_id=first.chunk.document_id,
                corpus_id=first.chunk.corpus_id,
                chunk_index=1,
                content="第二个片段",
                locator=Locator(page=2, section="2 结论"),
                token_count=5,
            ),
            document=first.document,
            corpus=first.corpus,
            vector_rank=2,
            lexical_rank=2,
        )
        return [first, second]


class TestKnowledgeRetrieval:
    def make_retrieved(
        self,
        chunk_id: str,
        *,
        vector_rank: int | None = None,
        lexical_rank: int | None = None,
    ) -> RetrievedChunk:
        chunk = Chunk(
            id=UUID(chunk_id),
            tenant_id=TENANT_A,
            document_id=UUID("0190f000-0000-7000-8000-0000000000d1"),
            corpus_id=UUID("0190f000-0000-7000-8000-0000000000e1"),
            chunk_index=0,
            content="内容",
            locator=Locator(page=1, section="1 引言"),
            token_count=10,
        )
        document = Document(
            id=chunk.document_id,
            tenant_id=TENANT_A,
            corpus_id=chunk.corpus_id,
            title="文献",
            authors=None,
            year=None,
            identifier=None,
            source_url=None,
            object_key=None,
            file_hash="hash",
            status="indexed",
            version=1,
        )
        corpus = Corpus(
            id=chunk.corpus_id,
            tenant_id=TENANT_A,
            name="文献库",
            source_type=SourceType.LITERATURE,
            visibility=CorpusVisibility.TENANT,
        )
        return RetrievedChunk(
            chunk=chunk,
            document=document,
            corpus=corpus,
            vector_rank=vector_rank,
            lexical_rank=lexical_rank,
        )

    def test_rrf_fusion_uses_k60_and_normalizes_scores(self) -> None:
        fusion = RRFFusion(k=60)
        assert fusion.k == 60
        both = self.make_retrieved(
            "0190f000-0000-7000-8000-0000000000f1", vector_rank=1, lexical_rank=1
        )
        lexical_only = self.make_retrieved("0190f000-0000-7000-8000-0000000000f2", lexical_rank=2)
        vector_only = self.make_retrieved("0190f000-0000-7000-8000-0000000000f3", vector_rank=2)
        fused = fusion.fuse([lexical_only, vector_only, both], top_k=3)
        assert [str(item.chunk.id) for item in fused] == [
            "0190f000-0000-7000-8000-0000000000f1",
            "0190f000-0000-7000-8000-0000000000f2",
            "0190f000-0000-7000-8000-0000000000f3",
        ]
        assert fused[0].score == 1.0
        assert abs(fused[1].score - (1 / 62) / (2 / 61)) < 1e-9
        assert fused[1].score == fused[2].score

    def test_rrf_fusion_drops_candidates_without_ranks_and_respects_top_k(self) -> None:
        fusion = RRFFusion()
        assert fusion.fuse([self.make_retrieved("0190f000-0000-7000-8000-0000000000f1")], 5) == []
        candidates = [
            self.make_retrieved(f"0190f000-0000-7000-8000-0000000000f{index}", lexical_rank=index)
            for index in range(1, 6)
        ]
        fused = fusion.fuse(candidates, top_k=2)
        assert len(fused) == 2

    async def ingest_doc(
        self, repository, embedder, tmp_path: Path, filename: str, content: str, **kwargs
    ):
        path = tmp_path / filename
        path.write_text(content, encoding="utf-8")
        return await IngestDocument(
            repository,
            InMemoryObjectStore(),
            KnowledgeParserRegistry.create(),
            Chunker(),
            embedder,
        ).execute(
            TENANT_A,
            kwargs.get("corpus") or CorpusSpec(name="文献库", source_type=SourceType.LITERATURE),
            path,
            kwargs.get("metadata"),
        )

    async def test_hybrid_retrieval_finds_chinese_and_english_documents(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_doc(
            repository,
            embedder,
            tmp_path,
            "zh.md",
            "# 成膜添加剂\n\n## 机理\n\n碳酸亚乙烯酯在正极表面优先氧化形成致密界面膜。",
            metadata=DocumentMetadata(title="中文文献", identifier="10.1/zh"),
        )
        await self.ingest_doc(
            repository,
            embedder,
            tmp_path,
            "en.md",
            ENGLISH_DOC,
            metadata=DocumentMetadata(title="English Paper", identifier="10.1/en"),
        )
        engine = RetrievalEngine(
            repository, embedder, options=RetrievalOptions(fallback_enabled=False)
        )
        chinese = await engine.search(
            TENANT_A, "member", SearchCriteria.from_request("碳酸亚乙烯酯 界面膜")
        )
        assert chinese.passages
        assert chinese.passages[0].document.identifier == "10.1/zh"
        english = await engine.search(
            TENANT_A, "member", SearchCriteria.from_request("vinylene carbonate interphase")
        )
        assert english.passages
        assert english.passages[0].document.identifier == "10.1/en"

    async def test_vector_only_match_via_scripted_synonyms(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_doc(
            repository,
            embedder,
            tmp_path,
            "en.md",
            ENGLISH_DOC,
            metadata=DocumentMetadata(title="English Paper", identifier="10.1/en"),
        )
        engine = RetrievalEngine(
            repository, embedder, options=RetrievalOptions(fallback_enabled=False)
        )
        result = await engine.search(TENANT_A, "member", SearchCriteria.from_request("SEI film"))
        assert result.passages
        assert result.passages[0].document.identifier == "10.1/en"

    async def test_agentic_fallback_rewrites_query_when_no_results(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_doc(
            repository,
            embedder,
            tmp_path,
            "en.md",
            ENGLISH_DOC,
            metadata=DocumentMetadata(title="English Paper", identifier="10.1/en"),
        )
        rewriter = ScriptedRewriter([["solid electrolyte interphase graphite anode"]])
        engine = RetrievalEngine(
            repository,
            embedder,
            rewriter=rewriter,
            options=RetrievalOptions(fallback_enabled=True),
        )
        result = await engine.search(TENANT_A, "member", SearchCriteria.from_request("负极界面膜"))
        assert result.fallback == AGENTIC_SEARCH_FALLBACK
        assert result.passages
        assert result.passages[0].document.identifier == "10.1/en"
        assert rewriter.calls and rewriter.calls[0][1] == 0
        assert result.low_confidence is False

    async def test_low_confidence_marks_result_when_score_below_threshold(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_doc(
            repository,
            embedder,
            tmp_path,
            "zh.md",
            "# 成膜添加剂\n\n## 机理\n\n碳酸亚乙烯酯在正极表面优先氧化形成致密界面膜。",
            metadata=DocumentMetadata(title="中文文献"),
        )
        engine = RetrievalEngine(
            repository,
            embedder,
            rewriter=ScriptedRewriter([]),
            options=RetrievalOptions(low_confidence_threshold=1.01, fallback_enabled=True),
        )
        result = await engine.search(
            TENANT_A, "member", SearchCriteria.from_request("碳酸亚乙烯酯")
        )
        assert result.passages
        assert result.fallback == AGENTIC_SEARCH_FALLBACK
        assert result.low_confidence is True

    async def test_no_results_is_empty_result_not_error(self, repository, embedder) -> None:
        engine = RetrievalEngine(
            repository, embedder, options=RetrievalOptions(fallback_enabled=False)
        )
        result = await engine.search(
            TENANT_A, "member", SearchCriteria.from_request("完全不存在的主题")
        )
        assert result.passages == []
        assert result.low_confidence is True
        assert result.fallback is None

    async def test_pluggable_reranker_can_reorder_results(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_doc(
            repository,
            embedder,
            tmp_path,
            "zh.md",
            "# 成膜添加剂\n\n## 机理\n\n碳酸亚乙烯酯在正极表面优先氧化形成致密界面膜。",
            metadata=DocumentMetadata(title="中文文献"),
        )

        engine = RetrievalEngine(
            TwoChunkRepository(repository),
            embedder,
            reranker=ReverseReranker(),
            options=RetrievalOptions(fallback_enabled=False),
        )
        result = await engine.search(
            TENANT_A, "member", SearchCriteria.from_request("碳酸亚乙烯酯")
        )
        assert result.passages[0].chunk.chunk_index == 1
