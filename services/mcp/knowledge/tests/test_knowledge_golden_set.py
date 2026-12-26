from __future__ import annotations

import json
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
from sextans.contracts import (
    CorpusVisibility,
    SearchKnowledgeOutput,
    SourceType,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "golden"
TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")

GOLDEN_DOCUMENTS = [
    (
        "literature_sei_zh.md",
        CorpusSpec(name="电解液文献库", source_type=SourceType.LITERATURE),
        DocumentMetadata(
            title="高镍三元正极电解液成膜添加剂研究进展",
            authors="张伟, 李娜",
            year=2023,
            identifier="10.1000/sextans.2023.001",
            source_url="https://example.org/literature/2023-001",
        ),
    ),
    (
        "patent_cei_zh.md",
        CorpusSpec(name="电解液专利库", source_type=SourceType.PATENT),
        DocumentMetadata(
            title="一种高镍三元锂电池电解液及添加剂",
            authors="宁德时代新能源科技股份有限公司",
            year=2022,
            identifier="CN114123456A",
            source_url="https://example.org/patent/CN114123456A",
        ),
    ),
    (
        "internal_report_zh.md",
        CorpusSpec(
            name="内部规范库",
            source_type=SourceType.INTERNAL_REPORT,
            visibility=CorpusVisibility.RESTRICTED,
            allowed_roles=("admin", "member"),
        ),
        DocumentMetadata(
            title="电解液配方内部规范",
            authors="研发中心",
            year=2024,
            identifier="SOP-EL-001",
        ),
    ),
    (
        "literature_sei_en.md",
        CorpusSpec(name="Electrolyte Literature", source_type=SourceType.LITERATURE),
        DocumentMetadata(
            title="Solid Electrolyte Interphase Formation on Graphite Anodes",
            authors="Smith, J.; Chen, L.",
            year=2021,
            identifier="10.1000/sextans.2021.007",
            source_url="https://example.org/literature/2021-007",
        ),
    ),
    (
        "distractor_zh.md",
        CorpusSpec(name="正极材料文献库", source_type=SourceType.LITERATURE),
        DocumentMetadata(
            title="高镍三元正极材料结构稳定性",
            authors="王强",
            year=2020,
            identifier="10.1000/sextans.2020.011",
        ),
    ),
]


class TestKnowledgeGoldenSet:
    async def seed_golden_corpus(self, repository, embedder) -> None:
        ingest = IngestDocument(
            repository,
            InMemoryObjectStore(),
            KnowledgeParserRegistry.create(),
            Chunker(),
            embedder,
        )
        for filename, corpus, metadata in GOLDEN_DOCUMENTS:
            await ingest.execute(TENANT_A, corpus, FIXTURES / filename, metadata)

    def payload(self, result) -> dict:
        assert result.structured_content is not None, result.content
        return result.structured_content

    async def test_golden_set_recall_and_citation_completeness(
        self, mcp_server, repository, embedder, issue_token, open_client
    ) -> None:
        await self.seed_golden_corpus(repository, embedder)
        cases = json.loads((FIXTURES / "golden_set.json").read_text(encoding="utf-8"))
        hits = 0
        async with open_client(mcp_server.base_url, issue_token(role="member")) as client:
            for case in cases:
                result = await client.call_tool_mcp(
                    "search_knowledge",
                    {"query": case["query"], "top_k": case["top_k"]},
                )
                assert result.is_error is False
                output = SearchKnowledgeOutput.model_validate(self.payload(result))
                assert output.ok is True
                identifiers = [card.identifier for card in output.passages]
                if case["expected_identifier"] in identifiers:
                    hits += 1
                for card in output.passages:
                    assert card.passage_id
                    assert card.corpus_id
                    assert card.title
                    assert card.excerpt
                    assert 0.0 <= card.score <= 1.0
                    assert card.locator.section or card.locator.page or card.locator.sheet
                assert output.passages, case["query"]
        recall = hits / len(cases)
        assert recall == 1.0, f"golden recall@{cases[0]['top_k']} = {recall}"

    async def test_golden_set_citations_trace_back_to_source_location(
        self, mcp_server, repository, embedder, issue_token, open_client
    ) -> None:
        await self.seed_golden_corpus(repository, embedder)
        async with open_client(mcp_server.base_url, issue_token(role="member")) as client:
            search = await client.call_tool_mcp(
                "search_knowledge", {"query": "成膜添加剂 添加量 内部规范", "top_k": 3}
            )
            output = SearchKnowledgeOutput.model_validate(self.payload(search))
            card = next(card for card in output.passages if card.identifier == "SOP-EL-001")
            assert card.source_type == SourceType.INTERNAL_REPORT
            assert card.locator.section == "3.2 成膜添加剂"
            assert card.authors_or_assignee == "研发中心"
            assert card.year == 2024
            assert "3–8 wt%" in card.excerpt

            passage = await client.call_tool_mcp("fetch_passage", {"passage_id": card.passage_id})
            detail = self.payload(passage)
            assert detail["ok"] is True
            assert detail["passage"]["locator"]["section"] == "3.2 成膜添加剂"
            assert "碳酸亚乙烯酯" in detail["passage"]["content"]
            assert detail["passage"]["identifier"] == "SOP-EL-001"
