from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    SCHEMA_VERSION,
    CorpusRecord,
    CorpusVisibility,
    EvidenceCard,
    FetchPassageInput,
    FetchPassageOutput,
    KnowledgeFilters,
    ListCorporaOutput,
    PassageDetail,
    PassageLocator,
    SchemaExporter,
    SearchKnowledgeInput,
    SearchKnowledgeOutput,
    SourceType,
)

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"


class TestKnowledgeContracts:
    def test_source_type_and_visibility_enums_match_spec(self) -> None:
        assert [item.value for item in SourceType] == ["literature", "patent", "internal_report"]
        assert [item.value for item in CorpusVisibility] == ["tenant", "restricted"]

    def test_list_corpora_output_contract(self) -> None:
        output = ListCorporaOutput(
            corpora=[
                CorpusRecord(
                    corpus_id="0190f000-0000-7000-8000-0000000000e1",
                    name="电解液文献库",
                    source_type=SourceType.LITERATURE,
                    visibility=CorpusVisibility.TENANT,
                    allowed_roles=[],
                    document_count=3,
                )
            ],
            total=1,
            summary="共 1 个语料库",
        )
        dumped = json.loads(output.model_dump_json())
        assert dumped["ok"] is True
        assert dumped["schema_version"] == SCHEMA_VERSION
        assert dumped["corpora"][0]["source_type"] == "literature"

    def test_search_knowledge_input_validation(self) -> None:
        parsed = SearchKnowledgeInput(
            query="成膜添加剂",
            corpus_ids=["c1"],
            source_types=["literature", "patent"],
            filters={"year_min": 2020, "author": "Zhang"},
            top_k=8,
        )
        assert parsed.top_k == 8
        assert parsed.filters == KnowledgeFilters(year_min=2020, author="Zhang")
        with pytest.raises(ValidationError):
            SearchKnowledgeInput(query="")
        with pytest.raises(ValidationError):
            SearchKnowledgeInput(query="x", top_k=0)
        with pytest.raises(ValidationError):
            SearchKnowledgeInput(query="x", filters={"unknown": 1})
        with pytest.raises(ValidationError):
            SearchKnowledgeInput(query="x", source_types=["blog"])

    def test_evidence_card_and_search_output_contract(self) -> None:
        card = EvidenceCard(
            passage_id="0190f000-0000-7000-8000-0000000000f1",
            corpus_id="0190f000-0000-7000-8000-0000000000e1",
            source_type=SourceType.PATENT,
            title="一种高镍三元电解液成膜添加剂",
            authors_or_assignee="宁德时代新能源科技股份有限公司",
            year=2023,
            identifier="CN114123456A",
            locator=PassageLocator(page=3, section="实施例 1"),
            excerpt="碳酸亚乙烯酯在正极表面优先氧化形成致密 CEI 膜。",
            score=0.82,
            url="https://example.com/patent/CN114123456A",
        )
        output = SearchKnowledgeOutput(
            query="成膜添加剂", passages=[card], total=1, summary="共命中 1 条文献依据"
        )
        dumped = json.loads(output.model_dump_json())
        assert dumped["ok"] is True
        locator = dumped["passages"][0]["locator"]
        assert locator["page"] == 3
        assert locator["section"] == "实施例 1"
        assert dumped["passages"][0]["authors_or_assignee"] == "宁德时代新能源科技股份有限公司"
        assert dumped["fallback"] is None
        assert dumped["low_confidence"] is False

    def test_search_knowledge_no_results_is_success(self) -> None:
        output = SearchKnowledgeOutput(
            query="不存在的主题", passages=[], total=0, summary="未找到相关文献依据"
        )
        dumped = json.loads(output.model_dump_json())
        assert dumped["ok"] is True
        assert dumped["passages"] == []

    def test_fetch_passage_contracts(self) -> None:
        assert FetchPassageInput(passage_id="p1").passage_id == "p1"
        with pytest.raises(ValidationError):
            FetchPassageInput(passage_id="")
        output = FetchPassageOutput(
            passage=PassageDetail(
                passage_id="p1",
                document_id="d1",
                corpus_id="c1",
                source_type=SourceType.INTERNAL_REPORT,
                title="电解液配方内部规范",
                authors_or_assignee="研发中心",
                year=2024,
                identifier="SOP-EL-001",
                locator=PassageLocator(section="3.2 成膜添加剂"),
                content="完整段落内容",
                excerpt="完整段落内容",
                url=None,
                metadata={"version": 1},
            ),
            summary="电解液配方内部规范 · 3.2 成膜添加剂",
        )
        assert json.loads(output.model_dump_json())["passage"]["content"] == "完整段落内容"

    def test_knowledge_json_schema_snapshots_match(self) -> None:
        exported = SchemaExporter.export()
        for filename in (
            "corpus_record.schema.json",
            "list_corpora_output.schema.json",
            "knowledge_filters.schema.json",
            "search_knowledge_input.schema.json",
            "evidence_card.schema.json",
            "search_knowledge_output.schema.json",
            "fetch_passage_input.schema.json",
            "passage_detail.schema.json",
            "fetch_passage_output.schema.json",
        ):
            assert filename in exported, f"{filename} missing from SchemaExporter"
            snapshot = json.loads((SCHEMA_DIR / filename).read_text())
            assert exported[filename] == snapshot, f"{filename} drifted; run `make schemas`"
