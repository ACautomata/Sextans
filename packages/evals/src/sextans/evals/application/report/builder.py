from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sextans.evals.application.metrics.model import CaseScore, ReviewScore
from sextans.evals.application.protocol import ToolProtocol
from sextans.evals.application.report.model import EvalReport, StageSummary


class ReportBuilder:
    """Aggregates per-case and review scores into an EvalReport."""

    def build(
        self,
        stage_scores: Mapping[str, Sequence[CaseScore]],
        review_score: ReviewScore,
        *,
        generated_at: str,
        provider: str,
        model: str,
        tool_mode: str,
        metadata: dict[str, Any] | None = None,
        tool_protocol: ToolProtocol | str = ToolProtocol.LEGACY_JSON,
    ) -> EvalReport:
        protocol = ToolProtocol.parse(tool_protocol).value
        labels = {**(metadata or {}), "tool_protocol": protocol}
        stages = {
            stage: self._stage_summary(stage, list(scores))
            for stage, scores in stage_scores.items()
        }
        overall = self._overall(stages, review_score)
        return EvalReport(
            generated_at=generated_at,
            provider=provider,
            model=model,
            tool_mode=tool_mode,
            stages=stages,
            review=review_score,
            overall=overall,
            metadata=labels,
            tool_protocol=protocol,
        )

    def _stage_summary(self, stage: str, scores: list[CaseScore]) -> StageSummary:
        count = len(scores)
        handoff_scores = [
            score.handoff.quality for score in scores if score.handoff.quality is not None
        ]
        return StageSummary(
            stage=stage,
            case_count=count,
            tool_call_accuracy=self._mean([score.tool_call.accuracy for score in scores]),
            tool_selection_accuracy=self._mean(
                [score.tool_call.selection_accuracy for score in scores]
            ),
            tool_argument_accuracy=self._mean(
                [score.tool_call.argument_accuracy for score in scores]
            ),
            citation_accuracy=self._mean([score.citation.accuracy for score in scores]),
            citation_traceability=self._mean([score.citation.traceability for score in scores]),
            citation_coverage=self._mean([score.citation.coverage for score in scores]),
            handoff_quality=self._mean(handoff_scores) if handoff_scores else None,
            artifact_accuracy=self._artifact_accuracy(scores),
            fabricated_citations=sum(len(score.citation.fabricated) for score in scores),
            missing_citations=sum(len(score.citation.missing) for score in scores),
            cases=tuple(scores),
        )

    def _overall(
        self, stages: Mapping[str, StageSummary], review_score: ReviewScore
    ) -> dict[str, float | None]:
        all_cases = [case for summary in stages.values() for case in summary.cases]
        handoff = [case.handoff.quality for case in all_cases if case.handoff.quality is not None]
        return {
            "tool_call_accuracy": self._mean([case.tool_call.accuracy for case in all_cases]),
            "citation_accuracy": self._mean([case.citation.accuracy for case in all_cases]),
            "handoff_quality": self._mean(handoff) if handoff else 0.0,
            "artifact_accuracy": self._artifact_accuracy(all_cases),
            "auto_review_accuracy": review_score.accuracy,
            "auto_review_false_positive_rate": review_score.false_positive_rate,
            "auto_review_false_negative_rate": review_score.false_negative_rate,
        }

    def _artifact_accuracy(self, cases: Sequence[CaseScore]) -> float | None:
        results = [case.handoff.artifact_ok for case in cases if case.handoff.artifact_applicable]
        if not results:
            return None
        return self._mean([1.0 if result else 0.0 for result in results])

    @staticmethod
    def _mean(values: Sequence[float]) -> float:
        if not values:
            return 0.0
        return sum(values) / len(values)
