from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol

from sextans.contracts import InterfaceDescriptor, PresentationDecision

from runtime.app.presentation.library import InterfaceSpec

PRESENTATION_CLASSIFIER_MARKER = "PRESENTATION_CLASSIFIER_V1"
PRESENTATION_FILTER_MARKER = "PRESENTATION_FILTER_V1"


@dataclass(frozen=True)
class TermMatcher:
    """Case-insensitive whole-word matching for one visible-language term."""

    term: str

    def matches(self, text: str) -> bool:
        body = r"\s+".join(re.escape(part) for part in self.term.split())
        pattern = rf"(?<![A-Za-z0-9_]){body}(?![A-Za-z0-9_])"
        return re.search(pattern, text, re.IGNORECASE) is not None


@dataclass(frozen=True)
class SourceToolResult:
    """Archived MCP tool result read back read-only for source comparison."""

    tool_call_id: str
    tool_name: str = ""
    found: bool = False
    complete: bool = False
    truncated: bool = False
    output: Any = None

    @property
    def usable(self) -> bool:
        return self.found and self.complete and not self.truncated

    def as_evidence(self) -> dict[str, Any]:
        return {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "output": self.output,
        }


class SourceToolResultReader(Protocol):
    """Read-only port fetching archived MCP results for source tool_call_ids."""

    async def read(self, tool_call_id: str, context: PresentationContext) -> SourceToolResult: ...


@dataclass(frozen=True)
class PresentationRules:
    """Versioned three-tier natural language presentation rules (product config)."""

    version: str
    hard_deny: tuple[str, ...]
    soft_deny: tuple[str, ...]
    allow: tuple[str, ...]
    source: str = ""


@dataclass(frozen=True)
class PresentationContext:
    """Identity and source evidence available to presentation rules and classifiers."""

    tenant_id: str
    user_id: str
    session_id: str
    actor_kind: str = "main_assistant"
    actor_id: str = "main"
    source_results: tuple[SourceToolResult, ...] = ()
    user_messages: tuple[str, ...] = ()
    developer_messages: tuple[str, ...] = ()
    tool_calls: tuple[dict[str, Any], ...] = ()
    mcp_results: tuple[dict[str, Any], ...] = ()
    rules: PresentationRules | None = None


@dataclass(frozen=True)
class PresentationViolation:
    """One deterministic presentation rule outcome in business language."""

    rule: str
    code: str
    message: str
    decision: PresentationDecision = PresentationDecision.DENY


@dataclass(frozen=True)
class PresentationOutcome:
    """A presentation decision (allow / downgrade / deny) with its audit reason."""

    decision: PresentationDecision
    reason: str
    rule: str = "presentation_rules"
    code: str | None = None
    source: str = ""
    classifier: str | None = None
    rule_tier: str = ""
    rules_version: str = ""
    rules_source: str = ""
    source_tool_call_ids: tuple[str, ...] = ()

    @property
    def denied(self) -> bool:
        return self.decision is PresentationDecision.DENY

    def as_dict(self) -> dict[str, Any]:
        """The contract-facing record: business reason plus audit metadata."""

        return {
            "decision": self.decision.value,
            "reason": self.reason,
            "rule": self.rule,
            "code": self.code,
            "rule_tier": self.rule_tier,
            "rules_version": self.rules_version,
            "rules_source": self.rules_source,
            "source_tool_call_ids": list(self.source_tool_call_ids),
            "source": self.source,
            "classifier": self.classifier,
        }

    def audit_dict(self) -> dict[str, Any]:
        """The raw-archive audit view including where the decision came from."""

        return self.as_dict()


@dataclass(frozen=True)
class DataReference:
    """One reference to an authoritative record of the current research task."""

    kind: str
    record_id: str

    @property
    def is_valid(self) -> bool:
        return bool(self.kind.strip() and self.record_id.strip())

    @property
    def canonical(self) -> str:
        return f"{self.kind.strip()}:{self.record_id.strip()}"


class DataReferenceExtractor(Protocol):
    """Extracts authoritative-data references from one interface descriptor.

    The free-view syntax for ``dataRef`` arrives with its own ticket; this port
    lets that adapter plug into the presentation gate without changing its rules.
    """

    def extract(self, descriptor: InterfaceDescriptor) -> tuple[DataReference, ...]: ...


class AuthoritativeRecordQuery(Protocol):
    """Async existence lookup scoped to the current research task and caller."""

    async def exists(self, reference: DataReference, context: PresentationContext) -> bool: ...


@dataclass(frozen=True)
class PresentationRuleContext:
    """Spec and caller identity available to every deterministic presentation rule."""

    spec: InterfaceSpec
    presentation: PresentationContext


class PresentationRule(Protocol):
    """One deterministic presentation rule checked with the active spec and caller."""

    async def check(
        self, descriptor: InterfaceDescriptor, context: PresentationRuleContext
    ) -> PresentationViolation | None: ...


class PresentationRuleSet(Protocol):
    """Ordered deterministic rules returning the first violation, if any."""

    async def first_violation(
        self, descriptor: InterfaceDescriptor, context: PresentationRuleContext
    ) -> PresentationViolation | None: ...


class PresentationReasonPolicy(Protocol):
    """Keeps user-facing presentation copy in business language."""

    def default_reason(self, decision: PresentationDecision) -> str: ...

    def sanitize(self, reason: str, decision: PresentationDecision) -> str: ...


class PresentationReviewer(Protocol):
    """Presentation review port used by the review coordinator and execution stack."""

    async def review(
        self, args: Any, context: PresentationContext
    ) -> tuple[InterfaceDescriptor | None, PresentationOutcome]: ...

    async def recheck(
        self, args: Any, context: PresentationContext
    ) -> tuple[InterfaceDescriptor | None, PresentationOutcome | None]: ...

    def deterministic_allow(self) -> PresentationOutcome: ...


class PresentationClassifier(Protocol):
    """Pluggable LLM classifier deciding allow / downgrade / deny after deterministic rules."""

    async def classify(
        self, descriptor: InterfaceDescriptor, context: PresentationContext
    ) -> PresentationOutcome: ...
