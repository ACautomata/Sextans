from __future__ import annotations

from sextans.contracts import ReviewDecision, ReviewMode

from runtime.app.review.classifier import ReviewClassifier
from runtime.app.review.model import (
    ClassifierVerdict,
    ReviewContext,
    ReviewOutcome,
    ReviewRequest,
)
from runtime.app.review.rules import DeterministicReviewRules


class ReviewPolicy:
    """Combines the deterministic rules layer with the optional pluggable classifier."""

    def __init__(
        self,
        rules: DeterministicReviewRules,
        classifier: ReviewClassifier | None = None,
        *,
        max_calls_per_window: int = 30,
        window_seconds: int = 60,
    ) -> None:
        self._rules = rules
        self._classifier = classifier
        self._max_calls_per_window = max_calls_per_window
        self._window_seconds = window_seconds

    @property
    def max_calls_per_window(self) -> int:
        return self._max_calls_per_window

    @property
    def window_seconds(self) -> int:
        return self._window_seconds

    def evaluate_rules(self, request: ReviewRequest, context: ReviewContext):
        return self._rules.evaluate(request, context)

    async def review(
        self,
        request: ReviewRequest,
        context: ReviewContext,
        *,
        use_classifier: bool = True,
    ) -> ReviewOutcome:
        evaluation = self._rules.evaluate(request, context)
        if not evaluation.allowed:
            primary = evaluation.primary
            assert primary is not None
            return ReviewOutcome(
                decision=ReviewDecision.DENY,
                reason=primary.message,
                rule=primary.rule,
                code=primary.code,
                source="rules",
            )
        if request.tool_name in {
            "validate_and_publish_formulation",
            "publish_ranked_candidates",
            "submit_experiment_planning_report",
        }:
            reason = (
                "提交实验规划报告会生成正式候选产物，自动核验不能替代独立人工确认，请核对报告依据与数值后再决定。"
                if request.tool_name == "submit_experiment_planning_report"
                else "发布正式候选具有后果；确定性核验不能替代独立人工确认"
            )
            return ReviewOutcome(
                decision=ReviewDecision.ESCALATE,
                reason=reason,
                rule="consequential_publication",
                code="PUBLICATION_CONFIRMATION_REQUIRED",
                source="rules",
            )
        if context.review_mode == ReviewMode.MANUAL.value:
            return ReviewOutcome(
                decision=ReviewDecision.ESCALATE,
                reason="当前会话为手动模式，每次查询前需您确认",
                rule="manual_mode",
                code="MANUAL_MODE",
                source="manual_mode",
            )
        if not use_classifier or self._classifier is None:
            return ReviewOutcome(
                decision=ReviewDecision.ALLOW,
                reason="符合当前已启用能力与参数要求",
                rule="deterministic_rules",
                source="rules",
            )
        try:
            verdict = await self._classifier.classify(request, context)
        except Exception:
            return ReviewOutcome(
                decision=ReviewDecision.ESCALATE,
                reason="自动审核暂不可用，需您确认",
                rule="classifier_unavailable",
                code="CLASSIFIER_UNAVAILABLE",
                source="classifier_unavailable",
            )
        return self._from_verdict(verdict)

    def _from_verdict(self, verdict: ClassifierVerdict) -> ReviewOutcome:
        decision = verdict.decision
        if decision not in (
            ReviewDecision.ALLOW,
            ReviewDecision.ESCALATE,
            ReviewDecision.DENY,
        ):
            decision = ReviewDecision.ESCALATE
        reason = (
            verdict.reason
            or {
                ReviewDecision.ALLOW: "符合当前任务范围",
                ReviewDecision.ESCALATE: "需您确认后继续",
                ReviewDecision.DENY: "超出允许范围",
            }[decision]
        )
        return ReviewOutcome(
            decision=decision, reason=reason, rule="classifier", source="classifier"
        )
