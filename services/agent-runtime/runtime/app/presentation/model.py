from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from sextans.contracts import InterfaceDescriptor, PresentationDecision


@dataclass(frozen=True)
class PresentationContext:
    """Identity available to presentation rules and classifiers for one review."""

    tenant_id: str
    user_id: str
    session_id: str
    actor_kind: str = "main_assistant"
    actor_id: str = "main"


@dataclass(frozen=True)
class PresentationViolation:
    """One deterministic presentation rule violation in business language."""

    rule: str
    code: str
    message: str


@dataclass(frozen=True)
class PresentationOutcome:
    """A presentation decision (allow / downgrade / deny) with its audit reason."""

    decision: PresentationDecision
    reason: str
    rule: str = "presentation_rules"
    code: str | None = None

    @property
    def denied(self) -> bool:
        return self.decision is PresentationDecision.DENY

    def as_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision.value,
            "reason": self.reason,
            "rule": self.rule,
            "code": self.code,
        }


class PresentationRule(Protocol):
    """One deterministic rule checked against the interface descriptor envelope."""

    def check(self, descriptor: InterfaceDescriptor, spec: Any) -> PresentationViolation | None: ...


class PresentationClassifier(Protocol):
    """Pluggable LLM classifier deciding allow / downgrade / deny after deterministic rules."""

    async def classify(
        self, descriptor: InterfaceDescriptor, context: PresentationContext
    ) -> PresentationOutcome: ...
