from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sextans.evals.application.dataset.model import EvalDataset, ReviewDataset
from sextans.evals.application.metrics.review import ReviewRateMetric
from sextans.evals.application.metrics.scorer import CaseScorer
from sextans.evals.application.protocol import ToolProtocol
from sextans.evals.application.report.builder import ReportBuilder
from sextans.evals.application.report.model import EvalReport
from sextans.evals.application.runner.review_evaluator import ReviewPolicyEvaluator
from sextans.evals.application.runner.runner import EvalRunner


class EvalService:
    """Runs every stage case and the auto-review samples, then builds the report."""

    def __init__(
        self,
        runner: EvalRunner,
        review_evaluator: ReviewPolicyEvaluator,
        scorer: CaseScorer | None = None,
        builder: ReportBuilder | None = None,
        review_metric: ReviewRateMetric | None = None,
    ) -> None:
        self._runner = runner
        self._review_evaluator = review_evaluator
        self._scorer = scorer or CaseScorer()
        self._builder = builder or ReportBuilder()
        self._review_metric = review_metric or ReviewRateMetric()

    async def evaluate(
        self,
        datasets: Mapping[str, EvalDataset],
        review_dataset: ReviewDataset,
        *,
        generated_at: str,
        provider: str,
        model: str,
        tool_mode: str,
        metadata: dict[str, Any] | None = None,
        tool_protocol: ToolProtocol | str = ToolProtocol.LEGACY_JSON,
    ) -> EvalReport:
        stage_scores = {}
        for stage, dataset in datasets.items():
            scores = []
            for case in dataset.cases:
                trace = await self._runner.run_case(case)
                scores.append(self._scorer.score(trace))
            stage_scores[stage] = scores
        predictions = await self._review_evaluator.predict(review_dataset.samples)
        review_score = self._review_metric.score(review_dataset.samples, predictions)
        return self._builder.build(
            stage_scores,
            review_score,
            generated_at=generated_at,
            provider=provider,
            model=model,
            tool_mode=tool_mode,
            metadata=metadata,
            tool_protocol=tool_protocol,
        )
