from __future__ import annotations

from dataclasses import replace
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
    coordinator while preserving the gate decision and audit metadata. After a
    human confirm or edit the presentation hard checks (deterministic rules,
    archived source records and source comparison rules) are re-run without
    repeating the LLM classifier; human edits never bypass hard denials.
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
        return self._finalize(outcome)

    async def recheck_after_gate(
        self,
        decision: dict[str, Any],
        context: PresentationContext,
        *,
        recheck_args: bool,
    ) -> None:
        if not self.applies_to(decision["tool_name"]):
            return
        descriptor = None
        if self._reviewer is None:
            outcome: PresentationOutcome | None = self._unavailable()
        else:
            descriptor, outcome = await self._reviewer.recheck(decision["args"], context)
        if outcome is not None:
            decision["presentation"] = self._finalize(outcome).as_dict()
            if outcome.decision is PresentationDecision.DENY:
                decision["decision"] = ReviewDecision.DENY.value
                decision["reason"] = outcome.reason
                decision["rule"] = outcome.rule
                decision["code"] = outcome.code
            else:
                decision["decision"] = ReviewDecision.ALLOW.value
            return
        source_ids = (
            tuple(descriptor.source_tool_call_ids) if descriptor is not None else ()
        )
        existing = decision.get("presentation")
        if not recheck_args and isinstance(existing, dict):
            # Unchanged args confirmed by a human: keep the real prior review audit
            # (classifier identifier, tier and source ids) instead of overwriting
            # it with a synthetic allow record.
            kept = dict(existing)
            if not kept.get("source_tool_call_ids") and source_ids:
                kept["source_tool_call_ids"] = list(source_ids)
            decision["presentation"] = kept
            return
        assert self._reviewer is not None
        allowed = self._reviewer.deterministic_allow(source_ids)
        decision["presentation"] = self._finalize(allowed).as_dict()

    def retry_limit_outcome(self, args: Any = None) -> PresentationOutcome:
        """Business-language denial used when the per-turn retry budget is exhausted."""
        return self._finalize(
            PresentationOutcome(
                decision=PresentationDecision.DENY,
                reason="本次回复中生成界面多次未通过展示核对，已停止继续生成界面，请改用文字说明结果",
                rule="presentation_retry_limit",
                code="PRESENTATION_RETRY_LIMIT",
                source="rules",
                rule_tier="hard_deny",
                source_tool_call_ids=self._source_ids_from_args(args),
                classifier=None,
            )
        )

    def _source_ids_from_args(self, args: Any) -> tuple[str, ...]:
        if not isinstance(args, dict):
            return ()
        raw_descriptor = args.get("descriptor")
        if not isinstance(raw_descriptor, dict):
            return ()
        raw_ids = raw_descriptor.get("source_tool_call_ids")
        if not isinstance(raw_ids, list):
            return ()
        return tuple(item for item in raw_ids if isinstance(item, str) and item)

    def _finalize(self, outcome: PresentationOutcome) -> PresentationOutcome:
        if self._reviewer is not None:
            return self._reviewer.finalize(outcome)
        tier = outcome.rule_tier
        if tier not in {"hard_deny", "soft_deny", "allow"}:
            if outcome.decision is PresentationDecision.DENY:
                tier = "hard_deny"
            elif outcome.decision is PresentationDecision.DOWNGRADE:
                tier = "soft_deny"
            else:
                tier = "allow"
        return replace(outcome, rule_tier=tier, source=outcome.source or "rules")

    def _unavailable(self) -> PresentationOutcome:
        return self._finalize(
            PresentationOutcome(
                decision=PresentationDecision.DENY,
                reason="呈现审核暂不可用",
                rule="presentation_unavailable",
                code="PRESENTATION_UNAVAILABLE",
                source="rules",
                rule_tier="hard_deny",
            )
        )
