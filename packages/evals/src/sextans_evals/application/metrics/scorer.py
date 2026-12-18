from __future__ import annotations

from sextans_evals.application.metrics.citations import CitationAccuracyMetric
from sextans_evals.application.metrics.handoff import HandoffQualityMetric
from sextans_evals.application.metrics.model import CaseScore
from sextans_evals.application.metrics.tool_calls import ToolCallAccuracyMetric
from sextans_evals.application.runner.model import CaseTrace


class CaseScorer:
    """Scores one CaseTrace across tool-call, citation and handoff/artifact metrics."""

    def __init__(
        self,
        tool_metric: ToolCallAccuracyMetric | None = None,
        citation_metric: CitationAccuracyMetric | None = None,
        handoff_metric: HandoffQualityMetric | None = None,
    ) -> None:
        self._tool_metric = tool_metric or ToolCallAccuracyMetric()
        self._citation_metric = citation_metric or CitationAccuracyMetric()
        self._handoff_metric = handoff_metric or HandoffQualityMetric()

    def score(self, trace: CaseTrace) -> CaseScore:
        return CaseScore(
            case_id=trace.case.case_id,
            stage=trace.case.stage,
            tool_call=self._tool_metric.score(trace),
            citation=self._citation_metric.score(trace),
            handoff=self._handoff_metric.score(trace),
            run_error=trace.run_error,
            handoff_error=trace.handoff_error,
        )
