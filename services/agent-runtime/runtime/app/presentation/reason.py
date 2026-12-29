from __future__ import annotations

from collections.abc import Sequence

from runtime.app.presentation.model import PresentationDecision, TermMatcher


class PresentationReasonGuard:
    """Keeps user-facing presentation copy in business language only.

    Banned terminology and internal identifiers (classifier, rule codes, framework
    names) never reach the interface; unsafe reasons fall back to a neutral
    business sentence for the decision.
    """

    INTERNAL_TERMS: tuple[str, ...] = (
        "classifier",
        "分类器",
        "presentation_classifier",
        "presentation_rules",
        "classifier_unavailable",
        "classifier_timeout",
        "classifier_unparseable",
        "openui",
        "dataref",
        "htmlview",
    )

    def __init__(self, banned_terms: Sequence[str]) -> None:
        self._banned_terms = tuple(banned_terms)

    @staticmethod
    def default_reason(decision: PresentationDecision) -> str:
        return {
            PresentationDecision.ALLOW: "符合当前展示范围",
            PresentationDecision.DOWNGRADE: "当前展示不适合完整渲染，已降级为文字说明",
            PresentationDecision.DENY: "该展示超出允许范围",
        }[decision]

    def sanitize(self, reason: str, decision: PresentationDecision) -> str:
        cleaned = " ".join(str(reason or "").split()).strip()
        if not cleaned or self._is_unsafe(cleaned):
            return self.default_reason(decision)
        return cleaned

    def _is_unsafe(self, reason: str) -> bool:
        if any(TermMatcher(term).matches(reason) for term in self._banned_terms):
            return True
        lowered = reason.lower()
        return any(term in lowered for term in self.INTERNAL_TERMS)
