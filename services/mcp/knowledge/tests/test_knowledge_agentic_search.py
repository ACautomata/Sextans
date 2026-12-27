from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from knowledge.adapter.llm.rewriter import LlmQueryRewriter
from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.adapter.storage.memory import InMemoryObjectStore
from knowledge.application.knowledge.chunker import Chunker
from knowledge.application.knowledge.ingest import (
    CorpusSpec,
    DocumentMetadata,
    IngestDocument,
)
from knowledge.application.knowledge.model import (
    Chunk,
    Corpus,
    Document,
    Locator,
    ScoredPassage,
    SearchCriteria,
)
from knowledge.application.knowledge.retriever import (
    AGENTIC_SEARCH_FALLBACK,
    RetrievalEngine,
    RetrievalOptions,
)
from knowledge.config import RetrievalSettings, Settings
from knowledge_support import ReplayChatProvider, ScriptedRewriter
from sextans.contracts import CorpusVisibility, SearchKnowledgeOutput, SourceType
from sextans.llm.provider import (
    ChatModel,
    LLMProvider,
    ModelEndpoint,
    ModelPurpose,
    ProviderSettings,
    ProviderUnavailableError,
    ScriptedChatProvider,
    ScriptedEmbeddingProvider,
)

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ENGLISH_DOC = (
    "# SEI Formation\n\n## Mechanism\n\nVinylene carbonate forms a dense solid "
    "electrolyte interphase film on graphite anodes."
)
CHINESE_DOC = "# 成膜添加剂\n\n## 机理\n\n碳酸亚乙烯酯在正极表面优先氧化形成致密界面膜。"


class RankOverrideRepository:
    """Forces every search hit to a fixed lexical rank to control the normalized RRF score."""

    def __init__(self, inner, lexical_rank: int) -> None:
        self._inner = inner
        self._lexical_rank = lexical_rank

    async def search(
        self, tenant_id, role, criteria, query_embedding, candidate_limit, min_similarity=0.0
    ):
        rows = await self._inner.search(
            tenant_id, role, criteria, query_embedding, candidate_limit, min_similarity
        )
        return [
            row.with_ranks(
                vector_rank=None,
                lexical_rank=self._lexical_rank,
                vector_score=None,
                lexical_score=None,
            )
            for row in rows[:1]
        ]

    async def get_passage(self, tenant_id, role, passage_id):
        return await self._inner.get_passage(tenant_id, role, passage_id)


class SlowPassageRepository:
    """Delays fetch_passage so the agentic-search budget can expire mid deep-read."""

    def __init__(self, inner, delay_seconds: float) -> None:
        self._inner = inner
        self._delay_seconds = delay_seconds

    async def search(
        self, tenant_id, role, criteria, query_embedding, candidate_limit, min_similarity=0.0
    ):
        return await self._inner.search(
            tenant_id, role, criteria, query_embedding, candidate_limit, min_similarity
        )

    async def get_passage(self, tenant_id, role, passage_id):
        await asyncio.sleep(self._delay_seconds)
        return await self._inner.get_passage(tenant_id, role, passage_id)


class RecordingExternalSearch:
    """Stub for the external-search-tool seam left open for a later version."""

    def __init__(self, passages: list[ScoredPassage], query: str) -> None:
        self._passages = passages
        self._query = query
        self.calls: list[str] = []

    async def search(self, tenant_id, role, criteria, query):
        self.calls.append(query)
        return list(self._passages) if query == self._query else []


class FailingRewriter:
    """Raises a provider error from rewrite() to exercise fallback degradation."""

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.calls = 0

    async def rewrite(self, query: str, round_index: int) -> list[str]:
        self.calls += 1
        raise self._error


class FailingChatResponder:
    """Simulates the knowledge_search LLM endpoint being unavailable."""

    def __call__(self, messages) -> str:
        raise ProviderUnavailableError("knowledge_search endpoint unavailable")


FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "agentic_search_replay.json"


class TestKnowledgeAgenticSearch:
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

    def make_passage(self, chunk_id: str, score: float, content: str = "内容") -> ScoredPassage:
        chunk = Chunk(
            id=UUID(chunk_id),
            tenant_id=TENANT_A,
            document_id=UUID("0190f000-0000-7000-8000-0000000000d9"),
            corpus_id=UUID("0190f000-0000-7000-8000-0000000000e9"),
            chunk_index=0,
            content=content,
            locator=Locator(page=1, section="1 引言"),
            token_count=10,
        )
        document = Document(
            id=chunk.document_id,
            tenant_id=TENANT_A,
            corpus_id=chunk.corpus_id,
            title="外部文献",
            authors=None,
            year=None,
            identifier="10.1/external",
            source_url=None,
            object_key=None,
            file_hash="hash",
            status="indexed",
            version=1,
        )
        corpus = Corpus(
            id=chunk.corpus_id,
            tenant_id=TENANT_A,
            name="外部语料",
            source_type=SourceType.LITERATURE,
            visibility=CorpusVisibility.TENANT,
        )
        return ScoredPassage(chunk=chunk, document=document, corpus=corpus, score=score)

    async def test_fallback_not_triggered_when_top_score_above_threshold(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_doc(repository, embedder, tmp_path, "zh.md", CHINESE_DOC)
        rewriter = ScriptedRewriter([["碳酸亚乙烯酯"]])
        engine = RetrievalEngine(
            repository,
            embedder,
            rewriter=rewriter,
            options=RetrievalOptions(fallback_enabled=True),
        )
        result = await engine.search(
            TENANT_A, "member", SearchCriteria.from_request("碳酸亚乙烯酯 成膜")
        )
        assert result.fallback is None
        assert result.low_confidence is False
        assert rewriter.calls == []

    async def test_fallback_triggered_when_top_score_below_configured_threshold(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_doc(repository, embedder, tmp_path, "zh.md", CHINESE_DOC)
        ranked = RankOverrideRepository(repository, lexical_rank=30)

        strict = RetrievalEngine(
            ranked,
            embedder,
            rewriter=ScriptedRewriter([]),
            options=RetrievalOptions(low_confidence_threshold=0.35, fallback_enabled=True),
        )
        triggered = await strict.search(
            TENANT_A, "member", SearchCriteria.from_request("碳酸亚乙烯酯")
        )
        assert triggered.fallback == AGENTIC_SEARCH_FALLBACK
        assert triggered.low_confidence is True

        lenient = RetrievalEngine(
            ranked,
            embedder,
            rewriter=ScriptedRewriter([]),
            options=RetrievalOptions(low_confidence_threshold=0.3, fallback_enabled=True),
        )
        not_triggered = await lenient.search(
            TENANT_A, "member", SearchCriteria.from_request("碳酸亚乙烯酯")
        )
        assert not_triggered.fallback is None
        assert not_triggered.low_confidence is False

    async def test_agentic_search_caps_iterations_at_three_rounds(
        self, repository, embedder
    ) -> None:
        rewriter = ScriptedRewriter([["改写一"], ["改写二"], ["改写三"], ["改写四"]])
        engine = RetrievalEngine(
            repository,
            embedder,
            rewriter=rewriter,
            options=RetrievalOptions(fallback_enabled=True),
        )
        result = await engine.search(
            TENANT_A, "member", SearchCriteria.from_request("完全不存在的主题")
        )
        assert result.fallback == AGENTIC_SEARCH_FALLBACK
        assert [call[1] for call in rewriter.calls] == [0, 1, 2]
        assert result.low_confidence is True

    async def test_agentic_search_respects_configured_max_rounds(
        self, repository, embedder
    ) -> None:
        rewriter = ScriptedRewriter([["改写一"], ["改写二"], ["改写三"]])
        engine = RetrievalEngine(
            repository,
            embedder,
            rewriter=rewriter,
            options=RetrievalOptions(fallback_enabled=True, max_fallback_rounds=2),
        )
        await engine.search(TENANT_A, "member", SearchCriteria.from_request("完全不存在的主题"))
        assert [call[1] for call in rewriter.calls] == [0, 1]

    async def test_agentic_search_budget_exhausted_before_first_round_marks_low_confidence(
        self, repository, embedder
    ) -> None:
        rewriter = ScriptedRewriter([["改写一"]])
        engine = RetrievalEngine(
            repository,
            embedder,
            rewriter=rewriter,
            options=RetrievalOptions(fallback_enabled=True, fallback_budget_seconds=0.0),
        )
        result = await engine.search(
            TENANT_A, "member", SearchCriteria.from_request("完全不存在的主题")
        )
        assert result.fallback == AGENTIC_SEARCH_FALLBACK
        assert result.low_confidence is True
        assert rewriter.calls == []

    async def test_agentic_search_timeout_returns_partial_results_marked_low_confidence(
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
        slow = SlowPassageRepository(repository, delay_seconds=0.5)
        rewriter = ScriptedRewriter([["solid electrolyte interphase graphite anode"]])
        engine = RetrievalEngine(
            slow,
            embedder,
            rewriter=rewriter,
            options=RetrievalOptions(fallback_enabled=True, fallback_budget_seconds=0.1),
        )
        result = await engine.search(TENANT_A, "member", SearchCriteria.from_request("负极界面膜"))
        assert result.fallback == AGENTIC_SEARCH_FALLBACK
        assert result.passages
        assert result.passages[0].document.identifier == "10.1/en"
        assert result.low_confidence is True

    async def test_rewriter_provider_error_degrades_to_partial_results_marked_low_confidence(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_doc(
            repository,
            embedder,
            tmp_path,
            "zh.md",
            CHINESE_DOC,
            metadata=DocumentMetadata(title="中文文献", identifier="10.1/zh"),
        )
        rewriter = FailingRewriter(ProviderUnavailableError("rewriter endpoint down"))
        engine = RetrievalEngine(
            repository,
            embedder,
            rewriter=rewriter,
            options=RetrievalOptions(low_confidence_threshold=1.01, fallback_enabled=True),
        )
        result = await engine.search(
            TENANT_A, "member", SearchCriteria.from_request("碳酸亚乙烯酯")
        )
        assert result.fallback == AGENTIC_SEARCH_FALLBACK
        assert result.passages
        assert result.passages[0].document.identifier == "10.1/zh"
        assert result.low_confidence is True
        assert rewriter.calls == 1

    async def test_mcp_search_returns_partial_results_when_rewriter_provider_fails(
        self, make_mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        await self.ingest_doc(
            repository,
            embedder,
            tmp_path,
            "zh.md",
            CHINESE_DOC,
            metadata=DocumentMetadata(title="中文文献", identifier="10.1/zh"),
        )
        provider = LLMProvider(
            ProviderSettings.from_env({"LLM_PROVIDER": "scripted", "ALLOW_DEV_DEFAULTS": "true"}),
            ScriptedChatProvider(responder=FailingChatResponder()),
            ScriptedEmbeddingProvider(),
        )
        retrieval = RetrievalSettings(
            fallback_enabled=True,
            low_confidence_threshold=1.01,
        )
        async with (
            make_mcp_server(llm_provider=provider, rewriter=None, retrieval=retrieval) as server,
            open_client(server.base_url, issue_token(role="member")) as client,
        ):
            result = await client.call_tool_mcp("search_knowledge", {"query": "碳酸亚乙烯酯"})
        output = SearchKnowledgeOutput.model_validate(self.tool_payload(result))
        assert output.ok is True
        assert output.fallback == AGENTIC_SEARCH_FALLBACK
        assert output.low_confidence is True
        assert output.passages
        assert output.passages[0].identifier == "10.1/zh"

    async def test_deep_read_boost_does_not_clear_low_confidence(
        self, repository, embedder, tmp_path
    ) -> None:
        await self.ingest_doc(
            repository,
            embedder,
            tmp_path,
            "zh.md",
            CHINESE_DOC,
            metadata=DocumentMetadata(title="中文文献", identifier="10.1/zh"),
        )
        ranked = RankOverrideRepository(repository, lexical_rank=30)
        rewriter = ScriptedRewriter([["碳酸亚乙烯酯 成膜"]])
        engine = RetrievalEngine(
            ranked,
            embedder,
            rewriter=rewriter,
            options=RetrievalOptions(low_confidence_threshold=0.35, fallback_enabled=True),
        )
        result = await engine.search(
            TENANT_A, "member", SearchCriteria.from_request("碳酸亚乙烯酯")
        )
        assert result.fallback == AGENTIC_SEARCH_FALLBACK
        assert result.passages
        assert result.passages[0].score > 0.35
        assert result.low_confidence is True

    async def test_external_search_tool_interface_is_consulted_during_fallback(
        self, repository, embedder
    ) -> None:
        external_passage = self.make_passage(
            "0190f000-0000-7000-8000-0000000000c1", 1.0, "外部检索结果"
        )
        external = RecordingExternalSearch([external_passage], query="外部检索词")
        rewriter = ScriptedRewriter([["外部检索词"]])
        engine = RetrievalEngine(
            repository,
            embedder,
            rewriter=rewriter,
            external_search=external,
            options=RetrievalOptions(fallback_enabled=True),
        )
        result = await engine.search(
            TENANT_A, "member", SearchCriteria.from_request("完全不存在的主题")
        )
        assert external.calls == ["外部检索词"]
        assert [str(item.chunk.id) for item in result.passages] == [
            "0190f000-0000-7000-8000-0000000000c1"
        ]
        assert result.low_confidence is False

    def load_replay_fixture(self) -> dict[str, object]:
        return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    def replay_record(self, case: str) -> dict[str, object]:
        fixture = self.load_replay_fixture()
        return next(record for record in fixture["records"] if record["case"] == case)

    def replay_rewriter(self, records: list[dict[str, object]]):
        provider = ReplayChatProvider(records)
        endpoint = ModelEndpoint(
            purpose=ModelPurpose.KNOWLEDGE_SEARCH,
            base_url="http://replay.local/v1",
            model="replay-knowledge-search",
        )
        return LlmQueryRewriter(ChatModel(provider, endpoint)), provider

    def tool_payload(self, result) -> dict:
        assert result.structured_content is not None, result.content
        return result.structured_content

    async def test_replay_trigger_falls_back_and_returns_evidence_cards(
        self, make_mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        record = self.replay_record("trigger")
        rewriter, provider = self.replay_rewriter([record])
        await self.ingest_doc(
            repository,
            embedder,
            tmp_path,
            "en.md",
            ENGLISH_DOC,
            metadata=DocumentMetadata(title="English Paper", identifier="10.1/en"),
        )
        async with (
            make_mcp_server(
                rewriter=rewriter, retrieval=RetrievalSettings(fallback_enabled=True)
            ) as server,
            open_client(server.base_url, issue_token(role="member")) as client,
        ):
            result = await client.call_tool_mcp("search_knowledge", {"query": record["query"]})
        output = SearchKnowledgeOutput.model_validate(self.tool_payload(result))
        assert output.ok is True
        assert output.fallback == AGENTIC_SEARCH_FALLBACK
        assert output.low_confidence is record["expected_low_confidence"]
        assert output.passages
        assert output.passages[0].identifier == "10.1/en"
        assert provider.calls == [record["query"]]

    async def test_replay_no_trigger_keeps_normal_results_without_calling_llm(
        self, make_mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        record = self.replay_record("no_trigger")
        rewriter, provider = self.replay_rewriter([record])
        await self.ingest_doc(repository, embedder, tmp_path, "zh.md", CHINESE_DOC)
        async with (
            make_mcp_server(
                rewriter=rewriter, retrieval=RetrievalSettings(fallback_enabled=True)
            ) as server,
            open_client(server.base_url, issue_token(role="member")) as client,
        ):
            result = await client.call_tool_mcp("search_knowledge", {"query": record["query"]})
        output = SearchKnowledgeOutput.model_validate(self.tool_payload(result))
        assert output.ok is True
        assert output.fallback is None
        assert output.low_confidence is record["expected_low_confidence"]
        assert output.passages
        assert provider.calls == []

    async def test_replay_timeout_returns_partial_results_marked_low_confidence(
        self, make_mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        record = self.replay_record("timeout")
        rewriter, provider = self.replay_rewriter([record])
        await self.ingest_doc(
            repository,
            embedder,
            tmp_path,
            "en.md",
            ENGLISH_DOC,
            metadata=DocumentMetadata(title="English Paper", identifier="10.1/en"),
        )
        retrieval = RetrievalSettings(
            fallback_enabled=True,
            low_confidence_threshold=1.01,
            fallback_budget_seconds=0.1,
        )
        async with (
            make_mcp_server(rewriter=rewriter, retrieval=retrieval) as server,
            open_client(server.base_url, issue_token(role="member")) as client,
        ):
            result = await client.call_tool_mcp("search_knowledge", {"query": record["query"]})
        output = SearchKnowledgeOutput.model_validate(self.tool_payload(result))
        assert output.ok is True
        assert output.fallback == AGENTIC_SEARCH_FALLBACK
        assert output.low_confidence is record["expected_low_confidence"]
        assert output.passages
        assert output.passages[0].identifier == "10.1/en"
        assert provider.calls == [record["query"], record["query"]]

    def test_retrieval_settings_defaults_and_env_overrides(self, monkeypatch) -> None:
        for name in (
            "KNOWLEDGE_LOW_CONFIDENCE_THRESHOLD",
            "KNOWLEDGE_FALLBACK_ENABLED",
            "KNOWLEDGE_FALLBACK_MAX_ROUNDS",
            "KNOWLEDGE_FALLBACK_BUDGET_SECONDS",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
        defaults = Settings.from_env().retrieval
        assert defaults.low_confidence_threshold == 0.35
        assert defaults.fallback_enabled is True
        assert defaults.fallback_max_rounds == 3
        assert defaults.fallback_budget_seconds == 30.0

        monkeypatch.setenv("KNOWLEDGE_LOW_CONFIDENCE_THRESHOLD", "0.5")
        monkeypatch.setenv("KNOWLEDGE_FALLBACK_ENABLED", "false")
        monkeypatch.setenv("KNOWLEDGE_FALLBACK_MAX_ROUNDS", "2")
        monkeypatch.setenv("KNOWLEDGE_FALLBACK_BUDGET_SECONDS", "5")
        overridden = Settings.from_env().retrieval
        assert overridden.low_confidence_threshold == 0.5
        assert overridden.fallback_enabled is False
        assert overridden.fallback_max_rounds == 2
        assert overridden.fallback_budget_seconds == 5.0

    async def test_application_wires_shared_provider_knowledge_search_rewriter(
        self, make_mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        provider_settings = ProviderSettings.from_env(
            {"LLM_PROVIDER": "scripted", "ALLOW_DEV_DEFAULTS": "true"}
        )
        provider = LLMProvider(
            provider_settings,
            ScriptedChatProvider(
                responder=lambda messages: '["solid electrolyte interphase graphite anode"]'
            ),
            ScriptedEmbeddingProvider(),
        )
        await self.ingest_doc(
            repository,
            embedder,
            tmp_path,
            "en.md",
            ENGLISH_DOC,
            metadata=DocumentMetadata(title="English Paper", identifier="10.1/en"),
        )
        async with (
            make_mcp_server(
                llm_provider=provider,
                rewriter=None,
                retrieval=RetrievalSettings(fallback_enabled=True),
            ) as server,
            open_client(server.base_url, issue_token(role="member")) as client,
        ):
            result = await client.call_tool_mcp("search_knowledge", {"query": "负极界面膜"})
        output = SearchKnowledgeOutput.model_validate(self.tool_payload(result))
        assert output.fallback == AGENTIC_SEARCH_FALLBACK
        assert output.low_confidence is False
        assert output.passages
        assert output.passages[0].identifier == "10.1/en"
