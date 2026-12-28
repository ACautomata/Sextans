from __future__ import annotations

from typing import Any

from sextans.contracts import INTERFACE_TOOL_NAME, PresentationDecision

from runtime.app.presentation import (
    PresentationContext,
    PresentationOutcome,
    PresentationReviewer,
)
from runtime.app.review.model import ReviewDecision, ReviewRequest


class InterfacePresentationReview:
    """Applies the presentation gate to interface generation calls and human gates.

    Keeps interface-specific presentation review out of the generic review
    coordinator while preserving the gate decision, audit metadata and the
    recheck performed after a human confirm or edit.
    """

    def __init__(self, reviewer: PresentationReviewer | None) -> None:
        self._reviewer = reviewer

    def applies_to(self, tool_name: str) -> bool:
        return tool_name == INTERFACE_TOOL_NAME

    async def decide(
        self, request: ReviewRequest, context: PresentationContext
    ) -> PresentationOutcome:
        if self._reviewer is None:
            return self._unavailable()
        _descriptor, outcome = await self._reviewer.review(request.args, context)
        return outcome

    async def recheck_after_gate(
        self,
        decision: dict[str, Any],
        context: PresentationContext,
        *,
        recheck_args: bool,
    ) -> None:
        if not self.applies_to(decision["tool_name"]):
            return
        if self._reviewer is None:
            outcome: PresentationOutcome | None = self._unavailable()
        else:
            _descriptor, outcome = await self._reviewer.recheck(decision["args"], context)
        if outcome is not None and outcome.decision is PresentationDecision.DENY:
            decision["decision"] = ReviewDecision.DENY.value
            decision["reason"] = outcome.reason
            decision["rule"] = outcome.rule
            decision["code"] = outcome.code
            decision["presentation"] = outcome.as_dict()
            decision["presentation_audit"] = outcome.audit_dict()
            return
        if outcome is not None:
            decision["decision"] = ReviewDecision.ALLOW.value
            decision["presentation"] = outcome.as_dict()
            decision["presentation_audit"] = outcome.audit_dict()
            return
        if recheck_args or decision.get("presentation") is None:
            assert self._reviewer is not None
            allowed = self._reviewer.deterministic_allow()
            decision["presentation"] = allowed.as_dict()
            decision["presentation_audit"] = allowed.audit_dict()

    def retry_limit_outcome(self) -> PresentationOutcome:
        """Business-language denial used when the per-turn retry budget is exhausted."""
        return PresentationOutcome(
            decision=PresentationDecision.DENY,
            reason="本次回复中生成界面多次未通过展示核对，已停止继续生成界面，请改用文字说明结果",
            rule="presentation_retry_limit",
            code="PRESENTATION_RETRY_LIMIT",
            source="rules",
            rule_tier="hard_deny",
        )

    def _unavailable(self) -> PresentationOutcome:
        return PresentationOutcome(
            decision=PresentationDecision.DENY,
            reason="呈现审核暂不可用",
            rule="presentation_unavailable",
            code="PRESENTATION_UNAVAILABLE",
            source="rules",
        )
