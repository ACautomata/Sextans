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

    def failure(self) -> tuple[str, str] | None:
        """Return (audit code, business reason) when unusable, else None."""
        if self.usable:
            return None
        if not self.found:
            return (
                "SOURCE_RECORD_MISSING",
                "界面标注的来源查询记录不存在于当前研发任务",
            )
        if self.truncated:
            return (
                "SOURCE_RECORD_TRUNCATED",
                "来源查询记录已被截断，无法核对界面展示的数据",
            )
        return (
            "SOURCE_RECORD_INCOMPLETE",
            "来源查询记录不完整，无法核对界面展示的数据",
        )

    def as_evidence(self) -> dict[str, Any]:
        return {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "output": self.output,
        }


class McpToolClassifier(Protocol):
    """Inner port identifying whether a tool name is an MCP query tool."""

    def is_mcp_tool(self, name: str) -> bool: ...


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
        """Single presentation/audit payload matching PresentationRecord fields.

        ``decision`` and ``reason`` (business Chinese, sanitized by the gate) are
        the user-facing side; ``rule``, ``code``, ``rule_tier``, ``rules_version``,
        ``rules_source``, ``source_tool_call_ids``, ``source`` and ``classifier``
        are internal audit metadata and must not be rendered as visible copy.
        The same dict is embedded as ``presentation`` on review decisions,
        ``review.decided`` archive records and ``GenerateInterfaceOutput``.
        """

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
    ) -> tuple[InterfaceDescriptor | None, PresentationOutcome | None]:
        """Runs deterministic and archived-source hard checks without the classifier."""
        ...

    def deterministic_allow(
        self, source_tool_call_ids: tuple[str, ...] = ()
    ) -> PresentationOutcome: ...

    def finalize(self, outcome: PresentationOutcome) -> PresentationOutcome:
        """Normalizes reason and audit fields (tier, rules version/source, source)."""
        ...


class PresentationClassifier(Protocol):
    """Pluggable LLM classifier deciding allow / downgrade / deny after deterministic rules."""

    async def classify(
        self, descriptor: InterfaceDescriptor, context: PresentationContext
    ) -> PresentationOutcome: ...
