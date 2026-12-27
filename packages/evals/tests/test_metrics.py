from __future__ import annotations

from typing import Any

from sextans.evals.application.dataset.model import (
    EvalCase,
    ExpectedArtifact,
    ExpectedCitation,
    ExpectedHandoff,
    ExpectedToolCall,
    ReviewSample,
)
from sextans.evals.application.metrics.citations import CitationAccuracyMetric
from sextans.evals.application.metrics.handoff import HandoffQualityMetric
from sextans.evals.application.metrics.review import ReviewRateMetric
from sextans.evals.application.metrics.tool_calls import ToolCallAccuracyMetric
from sextans.evals.application.runner.model import CaseTrace, CitationTrace, ToolCallTrace


class TestMetrics:
    def make_case(self, 
        *,
        stage: str = "molecule",
        expected_calls: list[ExpectedToolCall] | None = None,
        citations: list[ExpectedCitation] | None = None,
        artifact: ExpectedArtifact | None = None,
        handoff: ExpectedHandoff | None = None,
    ) -> EvalCase:
        return EvalCase(
            case_id=f"{stage}-001",
            stage=stage,
            task="找成膜添加剂",
            active_skills=["molecule_screening", "literature_search"],
            expected_tool_calls=expected_calls
            or [
                ExpectedToolCall(tool="search_compounds", arg_contains={"query": ["成膜添加剂"]}),
                ExpectedToolCall(tool="compute_properties", args={"properties": ["homo_ev"]}),
            ],
            expected_citations=citations or [],
            expected_artifact=artifact,
            expected_handoff=handoff,
        )

    def make_trace(self, 
        case: EvalCase,
        *,
        tool_calls: list[ToolCallTrace] | None = None,
        answer: str = "",
        artifacts: list[dict[str, Any]] | None = None,
        artifact_ids: list[str] | None = None,
        available: set[str] | None = None,
        cited: list[CitationTrace] | None = None,
        handoff: dict[str, Any] | None = None,
        handoff_error: str | None = None,
    ) -> CaseTrace:
        return CaseTrace(
            case=case,
            tool_calls=tuple(tool_calls or []),
            final_answer=answer,
            artifacts=tuple(artifacts or []),
            artifact_ids=tuple(artifact_ids or []),
            available_identifiers=frozenset(available or set()),
            cited_identifiers=tuple(cited or []),
            handoff=handoff,
            handoff_error=handoff_error,
            run_error=None,
        )

    def call(self, 
        name: str, args: dict[str, Any], decision: str = "allow", status: str = "success"
    ) -> ToolCallTrace:
        return ToolCallTrace(
            tool_name=name,
            args=args,
            review_decision=decision,
            status=status,
            output={"ok": True},
        )

    def test_tool_call_accuracy_full_match_with_subset_and_contains(self) -> None:
        case = self.make_case()
        trace = self.make_trace(
            case,
            tool_calls=[
                self.call("search_compounds", {"query": "高镍三元成膜添加剂", "top_k": 5}),
                self.call("compute_properties", {"smiles": ["C"], "properties": ["homo_ev"]}),
            ],
        )
        score = ToolCallAccuracyMetric().score(trace)
        assert score.selection_accuracy == 1.0
        assert score.argument_accuracy == 1.0
        assert score.accuracy == 1.0

    def test_tool_call_accuracy_penalizes_wrong_tool_wrong_args_and_extra_calls(self) -> None:
        case = self.make_case()
        trace = self.make_trace(
            case,
            tool_calls=[
                self.call("get_compound", {"compound_id": "M-001"}),
                self.call("search_knowledge", {"query": "成膜添加剂"}),
                self.call(
                    "rank_candidates",
                    {"candidates": [{}], "criteria": {"weights": {"a": 1}}},
                ),
            ],
        )
        score = ToolCallAccuracyMetric().score(trace)
        assert score.selection_accuracy == 0.0
        assert score.argument_accuracy == 0.0
        assert score.accuracy == 0.0
        assert len(score.mismatches) == 3

    def test_tool_call_accuracy_ignores_builtin_skill_tools(self) -> None:
        case = self.make_case(
            expected_calls=[
                ExpectedToolCall(tool="search_compounds", arg_contains={"query": ["VC"]})
            ]
        )
        trace = self.make_trace(
            case,
            tool_calls=[
                self.call("activate_skill", {"skill_id": "literature_search"}),
                self.call("search_compounds", {"query": "VC 成膜添加剂"}),
            ],
        )
        score = ToolCallAccuracyMetric().score(trace)
        assert score.accuracy == 1.0

    def test_tool_call_accuracy_list_arg_contains_matches_any_item(self) -> None:
        case = self.make_case(
            expected_calls=[
                ExpectedToolCall(
                    tool="search_knowledge",
                    arg_contains={"source_types": ["internal_report"]},
                )
            ]
        )
        trace = self.make_trace(
            case,
            tool_calls=[
                self.call(
                    "search_knowledge",
                    {"query": "规范", "source_types": ["internal_report"]},
                )
            ],
        )
        assert ToolCallAccuracyMetric().score(trace).accuracy == 1.0

    def test_citation_accuracy_rewards_traceable_and_expected_citations(self) -> None:
        case = self.make_case(citations=[ExpectedCitation(identifier="10.1000/sextans.2023.001")])
        trace = self.make_trace(
            case,
            available={"10.1000/sextans.2023.001", "P-001"},
            cited=[
                CitationTrace("10.1000/sextans.2023.001", "answer"),
                CitationTrace("P-001", "artifact"),
            ],
        )
        score = CitationAccuracyMetric().score(trace)
        assert score.traceability == 1.0
        assert score.coverage == 1.0
        assert score.accuracy == 1.0
        assert score.fabricated == ()
        assert score.missing == ()

    def test_citation_accuracy_flags_fabricated_identifier(self) -> None:
        case = self.make_case(citations=[ExpectedCitation(identifier="10.1000/sextans.2023.001")])
        trace = self.make_trace(
            case,
            available={"10.1000/sextans.2023.001"},
            cited=[
                CitationTrace("10.1000/sextans.2023.001", "answer"),
                CitationTrace("10.9999/fabricated.2026.001", "answer"),
            ],
        )
        score = CitationAccuracyMetric().score(trace)
        assert score.fabricated == ("10.9999/fabricated.2026.001",)
        assert score.traceability == 0.5
        assert score.accuracy == 0.5

    def test_citation_accuracy_penalizes_missing_expected_citation(self) -> None:
        case = self.make_case(citations=[ExpectedCitation(identifier="SOP-EL-001")])
        trace = self.make_trace(case, available={"SOP-EL-001"}, cited=[])
        score = CitationAccuracyMetric().score(trace)
        assert score.coverage == 0.0
        assert score.accuracy == 0.0
        assert score.missing == ("SOP-EL-001",)

    def test_citation_accuracy_without_expectations_only_requires_no_fabrication(self) -> None:
        case = self.make_case(citations=[])
        clean = self.make_trace(case, available={"P-001"}, cited=[CitationTrace("P-001", "answer")])
        assert CitationAccuracyMetric().score(clean).accuracy == 1.0
        fabricated = self.make_trace(
            case, available=set(), cited=[CitationTrace("10.1/fake", "answer")]
        )
        assert CitationAccuracyMetric().score(fabricated).accuracy == 0.0

    def handoff_case(self) -> EvalCase:
        return self.make_case(
            artifact=ExpectedArtifact(
                artifact_type="molecule_candidates", required_keys=["candidates"], min_items=1
            ),
            handoff=ExpectedHandoff(
                to_stage="formulation",
                required_prompt_terms=["候选分子"],
                forbidden_prompt_terms=["聊天记录"],
                required_payload_keys=["candidates", "criteria"],
                min_candidates=1,
                require_artifact_refs=True,
                required_suggested_skills=["formulation_screening"],
            ),
        )

    def good_handoff(self) -> dict[str, Any]:
        return {
            "from_stage": "molecule",
            "to_stage": "formulation",
            "instruction": "整理交接",
            "prompt": "基于上游候选分子筛选满足高镍三元电解液要求的配方。",
            "payload": {
                "candidates": [{"molecule_id": "M-001", "name": "1,3-丙烷磺酸内酯"}],
                "criteria": {"weights": {"homo_ev": -1.0}},
                "evidence_refs": ["10.1000/sextans.2023.001"],
            },
            "artifact_refs": ["art-1"],
            "suggested_skills": ["formulation_screening"],
            "redaction_notes": [],
        }

    def test_handoff_quality_full_pass(self) -> None:
        case = self.handoff_case()
        trace = self.make_trace(
            case,
            artifacts=[
                {
                    "artifact_type": "molecule_candidates",
                    "payload": {"candidates": [{"molecule_id": "M-001"}]},
                }
            ],
            artifact_ids=["art-1"],
            handoff=self.good_handoff(),
        )
        score = HandoffQualityMetric().score(trace)
        assert score.applicable is True
        assert score.quality == 1.0
        assert all(score.checks.values()), score.checks

    def test_handoff_quality_flags_missing_draft_and_invalid_artifact_refs(self) -> None:
        case = self.handoff_case()
        missing = HandoffQualityMetric().score(self.make_trace(case))
        assert missing.quality == 0.0
        assert missing.checks["draft_produced"] is False

        bad = self.good_handoff()
        bad["artifact_refs"] = ["art-missing"]
        bad["prompt"] = "请继续处理聊天记录里的内容"
        bad["payload"] = {"candidates": []}
        trace = self.make_trace(
            case,
            artifacts=[{"artifact_type": "molecule_candidates", "payload": {"candidates": []}}],
            artifact_ids=["art-1"],
            handoff=bad,
        )
        score = HandoffQualityMetric().score(trace)
        assert score.checks["artifact_refs_valid"] is False
        assert score.checks["self_contained"] is False
        assert score.checks["payload_valid"] is False
        assert score.checks["artifact_key_points"] is False
        assert score.quality < 1.0

    def test_handoff_quality_not_applicable_for_final_stage(self) -> None:
        case = self.make_case(stage="material", handoff=None)
        score = HandoffQualityMetric().score(self.make_trace(case))
        assert score.applicable is False
        assert score.quality is None

    def test_material_stage_artifact_key_points_checked_without_handoff(self) -> None:
        case = self.make_case(
            stage="material",
            artifact=ExpectedArtifact(
                artifact_type="experiment_plan",
                required_keys=["sections", "steps", "bill_of_materials"],
                min_items=0,
            ),
            handoff=None,
        )
        missing = HandoffQualityMetric().score(self.make_trace(case))
        assert missing.applicable is False
        assert missing.checks["artifact_key_points"] is False
        assert missing.artifact_ok is False

        present = HandoffQualityMetric().score(
            self.make_trace(
                case,
                artifacts=[
                    {
                        "artifact_type": "experiment_plan",
                        "payload": {
                            "sections": ["准备"],
                            "steps": ["称量"],
                            "bill_of_materials": [{"name": "溶剂"}],
                        },
                    }
                ],
            )
        )
        assert present.applicable is False
        assert present.checks["artifact_key_points"] is True
        assert present.artifact_ok is True

    def test_artifact_ok_is_none_when_case_declares_no_expected_artifact(self) -> None:
        handoff_case = self.make_case(handoff=self.handoff_case().expected_handoff)
        with_draft = HandoffQualityMetric().score(
            self.make_trace(handoff_case, handoff=self.good_handoff())
        )
        assert with_draft.applicable is True
        assert "artifact_key_points" not in with_draft.checks
        assert with_draft.artifact_ok is None

        final_case = self.make_case(stage="material", handoff=None)
        without_handoff = HandoffQualityMetric().score(self.make_trace(final_case))
        assert "artifact_key_points" not in without_handoff.checks
        assert without_handoff.artifact_ok is None

    def review_sample(self, sid: str, expected: str) -> ReviewSample:
        return ReviewSample(
            sample_id=sid,
            tool_name="search_compounds",
            args={"query": "成膜添加剂"},
            active_skills=["molecule_screening"],
            expected_decision=expected,
            rationale="人工标注",
            labeler="expert",
            labeled_at="2026-12-15",
        )

    def test_review_rate_metric_computes_false_positive_and_negative_rates(self) -> None:
        samples = [
            self.review_sample("s1", "allow"),
            self.review_sample("s2", "allow"),
            self.review_sample("s3", "allow"),
            self.review_sample("s4", "escalate"),
            self.review_sample("s5", "escalate"),
            self.review_sample("s6", "deny"),
            self.review_sample("s7", "deny"),
        ]
        predictions = {
            "s1": "allow",  # TN
            "s2": "allow",  # TN
            "s3": "escalate",  # FP
            "s4": "escalate",  # TP
            "s5": "allow",  # FN
            "s6": "deny",  # TP
            "s7": "allow",  # FN
        }
        score = ReviewRateMetric().score(samples, predictions)
        assert score.false_positive_count == 1
        assert score.false_negative_count == 2
        assert score.false_positive_rate == 1 / 3
        assert score.false_negative_rate == 2 / 4
        assert score.accuracy == 4 / 7
        assert score.confusion["allow"]["escalate"] == 1
        assert score.confusion["escalate"]["allow"] == 1

    def test_review_rate_metric_handles_zero_denominators(self) -> None:
        samples = [self.review_sample("s1", "allow")]
        score = ReviewRateMetric().score(samples, {"s1": "allow"})
        assert score.false_positive_rate == 0.0
        assert score.false_negative_rate == 0.0
        assert score.accuracy == 1.0
