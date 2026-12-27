from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sextans.evals.application.metrics.model import CaseScore, ReviewScore
from sextans.evals.application.protocol import ToolProtocol


@dataclass(frozen=True)
class StageSummary:
    """Aggregated evaluation metrics for one stage dataset."""

    stage: str
    case_count: int
    tool_call_accuracy: float
    tool_selection_accuracy: float
    tool_argument_accuracy: float
    citation_accuracy: float
    citation_traceability: float
    citation_coverage: float
    handoff_quality: float | None
    artifact_accuracy: float | None
    fabricated_citations: int
    missing_citations: int
    cases: tuple[CaseScore, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "case_count": self.case_count,
            "tool_call_accuracy": self.tool_call_accuracy,
            "tool_selection_accuracy": self.tool_selection_accuracy,
            "tool_argument_accuracy": self.tool_argument_accuracy,
            "citation_accuracy": self.citation_accuracy,
            "citation_traceability": self.citation_traceability,
            "citation_coverage": self.citation_coverage,
            "handoff_quality": self.handoff_quality,
            "artifact_accuracy": self.artifact_accuracy,
            "fabricated_citations": self.fabricated_citations,
            "missing_citations": self.missing_citations,
            "cases": [case.to_dict() for case in self.cases],
        }


@dataclass(frozen=True)
class EvalReport:
    """Complete offline evaluation report, rendered to JSON and Markdown artifacts."""

    generated_at: str
    provider: str
    model: str
    tool_mode: str
    stages: dict[str, StageSummary]
    review: ReviewScore
    overall: dict[str, float | None]
    metadata: dict[str, Any] = field(default_factory=dict)
    tool_protocol: str = ToolProtocol.LEGACY_JSON.value

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "provider": self.provider,
            "model": self.model,
            "tool_mode": self.tool_mode,
            "tool_protocol": self.tool_protocol,
            "metadata": self.metadata,
            "overall": self.overall,
            "stages": {stage: summary.to_dict() for stage, summary in self.stages.items()},
            "review": {
                "sample_count": self.review.sample_count,
                "accuracy": self.review.accuracy,
                "false_positive_rate": self.review.false_positive_rate,
                "false_negative_rate": self.review.false_negative_rate,
                "false_positive_count": self.review.false_positive_count,
                "false_negative_count": self.review.false_negative_count,
                "confusion": self.review.confusion,
                "samples": [
                    {
                        "sample_id": item.sample_id,
                        "expected": item.expected,
                        "predicted": item.predicted,
                        "correct": item.correct,
                        "error_kind": item.error_kind,
                    }
                    for item in self.review.samples
                ],
            },
        }
