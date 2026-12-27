from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ToolCallScore:
    """Per-case tool call accuracy split into tool selection and argument correctness."""

    selection_accuracy: float
    argument_accuracy: float
    accuracy: float
    mismatches: tuple[str, ...] = ()


@dataclass(frozen=True)
class CitationScore:
    """Per-case citation accuracy: traceability to real passages and coverage of expectations."""

    traceability: float
    coverage: float
    accuracy: float
    fabricated: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    cited_count: int = 0


@dataclass(frozen=True)
class HandoffScore:
    """Per-case handoff document quality; ``quality`` is None for the final stage."""

    applicable: bool
    quality: float | None
    checks: dict[str, bool] = field(default_factory=dict)

    @property
    def artifact_ok(self) -> bool | None:
        """Artifact key-point result; ``None`` when the case declares no expected artifact."""
        return self.checks.get("artifact_key_points")

    @property
    def artifact_applicable(self) -> bool:
        return self.artifact_ok is not None


@dataclass(frozen=True)
class ReviewSampleScore:
    sample_id: str
    expected: str
    predicted: str
    correct: bool
    error_kind: str | None = None


@dataclass(frozen=True)
class ReviewScore:
    """Auto-review false positive / false negative rates against human labels."""

    sample_count: int
    accuracy: float
    false_positive_rate: float
    false_negative_rate: float
    false_positive_count: int
    false_negative_count: int
    confusion: dict[str, dict[str, int]]
    samples: tuple[ReviewSampleScore, ...] = ()


@dataclass(frozen=True)
class CaseScore:
    """All metric scores for one evaluation case."""

    case_id: str
    stage: str
    tool_call: ToolCallScore
    citation: CitationScore
    handoff: HandoffScore
    run_error: str | None = None
    handoff_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "stage": self.stage,
            "tool_call_accuracy": self.tool_call.accuracy,
            "tool_selection_accuracy": self.tool_call.selection_accuracy,
            "tool_argument_accuracy": self.tool_call.argument_accuracy,
            "tool_mismatches": list(self.tool_call.mismatches),
            "citation_accuracy": self.citation.accuracy,
            "citation_traceability": self.citation.traceability,
            "citation_coverage": self.citation.coverage,
            "fabricated_citations": list(self.citation.fabricated),
            "missing_citations": list(self.citation.missing),
            "handoff_quality": self.handoff.quality,
            "handoff_checks": dict(self.handoff.checks),
            "artifact_applicable": self.handoff.artifact_applicable,
            "artifact_ok": self.handoff.artifact_ok,
            "run_error": self.run_error,
            "handoff_error": self.handoff_error,
        }
