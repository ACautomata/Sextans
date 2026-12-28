from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any

from pydantic import ValidationError
from sextans.contracts import (
    GenerateInterfaceInput,
    InterfaceDescriptor,
    PresentationDecision,
)

from runtime.app.presentation.library import InterfaceSpec
from runtime.app.presentation.model import (
    PresentationClassifier,
    PresentationContext,
    PresentationOutcome,
    PresentationReasonPolicy,
    PresentationRuleContext,
    PresentationRules,
    PresentationRuleSet,
    PresentationViolation,
    SourceToolResult,
    SourceToolResultReader,
)
from runtime.app.presentation.rules import MessageSurfaceRule

logger = logging.getLogger(__name__)

VALID_RULE_TIERS = frozenset({"hard_deny", "soft_deny", "allow"})


class PresentationGate:
    """Deterministic presentation rules followed by an optional pluggable classifier.

    Every dependency (spec, ordered rule set, reason policy and classifier) is
    injected by the composition root; the gate performs no I/O and constructs no
    concrete adapters. Deterministic rules always run first and deny invalid
    envelopes, missing or malformed source annotations, oversized programs,
    forbidden statements, non-deterministic functions, symbols outside the
    build-time whitelist, banned terminology, missing roots and unbound detail
    surfaces without calling the classifier. The gate then fetches archived MCP
    source results through the injected SourceToolResultReader port (read-only);
    missing, truncated or unreadable records deny before classification. The
    classifier can allow, downgrade or deny over the surviving interfaces.
    Classifier timeout, call failure, unparseable output or an invalid decision
    always fail closed to DENY (never allow or silently downgrade), recording the
    internal cause in ``code`` and ``source="classifier_unavailable"`` while keeping
    ``reason`` in business Chinese.
    """

    def __init__(
        self,
        *,
        spec: InterfaceSpec,
        rules: PresentationRuleSet,
        reason_policy: PresentationReasonPolicy,
        context_rules: PresentationRuleSet | None = None,
        classifier: PresentationClassifier | None = None,
        classifier_timeout_seconds: float = 15.0,
        source_reader: SourceToolResultReader | None = None,
        rules_config: PresentationRules | None = None,
        source_rules: PresentationRuleSet | None = None,
    ) -> None:
        self._spec = spec
        self._rules = rules
        self._context_rules = context_rules
        self._reason_policy = reason_policy
        self._classifier = classifier
        self._classifier_timeout_seconds = classifier_timeout_seconds
        self._source_reader = source_reader
        self._rules_config = rules_config
        self._source_rules = source_rules

    @property
    def spec(self) -> InterfaceSpec:
        return self._spec

    def deterministic_allow(
        self, source_tool_call_ids: tuple[str, ...] = ()
    ) -> PresentationOutcome:
        return self._finalize(
            PresentationOutcome(
                decision=PresentationDecision.ALLOW,
                reason="界面描述符合受控组件与确定性要求",
                rule="presentation_rules",
                source="rules",
                rule_tier="allow",
                source_tool_call_ids=source_tool_call_ids,
            )
        )

    async def evaluate(
        self, args: Any, context: PresentationContext
    ) -> tuple[InterfaceDescriptor | None, PresentationOutcome | None]:
        """Returns (descriptor, None) when rules pass; (descriptor|None, denial) otherwise."""
        raw_descriptor = args.get("descriptor") if isinstance(args, dict) else None
        if isinstance(raw_descriptor, dict):
            program = raw_descriptor.get("program")
            if isinstance(program, str) and len(program) > self._spec.program_max_chars:
                return None, self._finalize(
                    PresentationOutcome(
                        decision=PresentationDecision.DENY,
                        reason=f"界面程序超过长度上限（最多 {self._spec.program_max_chars} 字符）",
                        rule="interface_size",
                        code="INTERFACE_TOO_LARGE",
                        source="rules",
                        rule_tier="hard_deny",
                    )
                )
        if not isinstance(raw_descriptor, dict):
            return None, self._invalid_envelope()
        try:
            validated = GenerateInterfaceInput.model_validate(args)
        except ValidationError:
            if isinstance(raw_descriptor, dict) and MessageSurfaceRule.is_forbidden_surface(
                raw_descriptor.get("surface")
            ):
                return None, self._outcome_from_violation(MessageSurfaceRule.violation())
            return None, self._invalid_envelope()
        descriptor = validated.descriptor
        violation = await self._rules.first_violation(
            descriptor, PresentationRuleContext(spec=self._spec, presentation=context)
        )
        if violation is not None:
            return descriptor, self._outcome_from_violation(
                violation, descriptor.source_tool_call_ids
            )
        return descriptor, None

    def _outcome_from_violation(
        self, violation: PresentationViolation, source_ids: list[str] | None = None
    ) -> PresentationOutcome:
        return self._finalize(
            PresentationOutcome(
                decision=violation.decision,
                reason=violation.message,
                rule=violation.rule,
                code=violation.code,
                source="rules",
                rule_tier="hard_deny" if violation.decision is PresentationDecision.DENY else "",
                source_tool_call_ids=tuple(source_ids or ()),
            )
        )

    async def recheck(
        self, args: Any, context: PresentationContext
    ) -> tuple[InterfaceDescriptor | None, PresentationOutcome | None]:
        """Runs deterministic rules and context checks without the classifier."""

        descriptor, deterministic = await self.evaluate(args, context)
        if deterministic is not None or descriptor is None or self._context_rules is None:
            return descriptor, deterministic
        violation = await self._context_rules.first_violation(
            descriptor, PresentationRuleContext(spec=self._spec, presentation=context)
        )
        if violation is not None:
            return descriptor, self._outcome_from_violation(
                violation, descriptor.source_tool_call_ids
            )
        return descriptor, None

    async def review(
        self, args: Any, context: PresentationContext
    ) -> tuple[InterfaceDescriptor | None, PresentationOutcome]:
        descriptor, deterministic = await self.recheck(args, context)
        if deterministic is not None:
            return descriptor, deterministic
        assert descriptor is not None
        source_ids = tuple(descriptor.source_tool_call_ids)
        source_results, source_failure = await self._load_source_results(descriptor, context)
        if source_failure is not None:
            return descriptor, self._finalize(
                replace(source_failure, source_tool_call_ids=source_ids)
            )
        enriched_context = replace(
            context,
            source_results=source_results,
            rules=self._rules_config or context.rules,
        )
        if self._source_rules is not None:
            violation = await self._source_rules.first_violation(
                descriptor,
                PresentationRuleContext(spec=self._spec, presentation=enriched_context),
            )
            if violation is not None:
                return descriptor, self._outcome_from_violation(
                    violation, descriptor.source_tool_call_ids
                )
        if self._classifier is None:
            return descriptor, self.deterministic_allow(source_ids)
        try:
            verdict = await self._classify_with_timeout(descriptor, enriched_context)
        except TimeoutError:
            logger.warning("presentation classifier timed out for session %s", context.session_id)
            return descriptor, self._finalize(
                PresentationOutcome(
                    decision=PresentationDecision.DENY,
                    reason="展示核对超时，暂时无法确认展示内容准确，请稍后重试或改用文字说明",
                    rule="classifier_unavailable",
                    code="CLASSIFIER_TIMEOUT",
                    source="classifier_unavailable",
                    classifier=self._classifier_identifier(),
                    rule_tier="hard_deny",
                    source_tool_call_ids=source_ids,
                )
            )
        except Exception:
            logger.exception("presentation classifier failed for session %s", context.session_id)
            return descriptor, self._finalize(
                PresentationOutcome(
                    decision=PresentationDecision.DENY,
                    reason="展示核对暂时不可用，为避免展示错误信息已停止生成界面，请重试或改用文字说明",
                    rule="classifier_unavailable",
                    code="CLASSIFIER_UNAVAILABLE",
                    source="classifier_unavailable",
                    classifier=self._classifier_identifier(),
                    rule_tier="hard_deny",
                    source_tool_call_ids=source_ids,
                )
            )
        return descriptor, self._from_verdict(verdict, source_ids)

    async def _load_source_results(
        self, descriptor: InterfaceDescriptor, context: PresentationContext
    ) -> tuple[tuple[SourceToolResult, ...], PresentationOutcome | None]:
        if self._source_reader is None:
            return (), self._source_failure(
                "SOURCE_RECORD_UNAVAILABLE", "暂无法核实界面标注的来源查询记录"
            )
        results: list[SourceToolResult] = []
        for tool_call_id in descriptor.source_tool_call_ids:
            try:
                result = await self._source_reader.read(tool_call_id, context)
            except Exception:
                logger.exception("archived source lookup failed in session %s", context.session_id)
                return (), self._source_failure(
                    "SOURCE_RECORD_UNAVAILABLE", "暂无法核实界面标注的来源查询记录"
                )
            if not result.found:
                return (), self._source_failure(
                    "SOURCE_RECORD_MISSING", "界面标注的来源查询记录不存在于当前研发任务"
                )
            if result.truncated:
                return (), self._source_failure(
                    "SOURCE_RECORD_TRUNCATED", "来源查询记录已被截断，无法核对界面展示的数据"
                )
            if not result.complete:
                return (), self._source_failure(
                    "SOURCE_RECORD_INCOMPLETE", "来源查询记录不完整，无法核对界面展示的数据"
                )
            results.append(result)
        return tuple(results), None

    def _source_failure(self, code: str, message: str) -> PresentationOutcome:
        return PresentationOutcome(
            decision=PresentationDecision.DENY,
            reason=message,
            rule="interface_source",
            code=code,
            source="rules",
            rule_tier="hard_deny",
        )

    async def _classify_with_timeout(
        self, descriptor: InterfaceDescriptor, context: PresentationContext
    ) -> PresentationOutcome:
        assert self._classifier is not None
        if self._classifier_timeout_seconds <= 0:
            return await self._classifier.classify(descriptor, context)
        return await asyncio.wait_for(
            self._classifier.classify(descriptor, context),
            timeout=self._classifier_timeout_seconds,
        )

    def _from_verdict(
        self, verdict: Any, source_ids: tuple[str, ...] = ()
    ) -> PresentationOutcome:
        if not isinstance(verdict, PresentationOutcome):
            return self._invalid_verdict(source_ids)
        try:
            decision = PresentationDecision(verdict.decision)
        except (ValueError, TypeError):
            return self._invalid_verdict(source_ids, verdict)
        reason = verdict.reason or self._reason_policy.default_reason(decision)
        rule_tier = verdict.rule_tier if verdict.rule_tier in VALID_RULE_TIERS else ""
        if decision is PresentationDecision.DENY and verdict.code and not rule_tier:
            rule_tier = "hard_deny"
        return self._finalize(
            PresentationOutcome(
                decision=decision,
                reason=reason,
                rule=verdict.rule or "presentation_classifier",
                code=verdict.code,
                source=verdict.source or "classifier",
                classifier=verdict.classifier or self._classifier_identifier(),
                rule_tier=rule_tier,
                source_tool_call_ids=source_ids,
            )
        )

    def _invalid_verdict(
        self, source_ids: tuple[str, ...], verdict: Any = None
    ) -> PresentationOutcome:
        classifier = verdict.classifier if isinstance(verdict, PresentationOutcome) else None
        return self._finalize(
            PresentationOutcome(
                decision=PresentationDecision.DENY,
                reason="展示核对未返回明确结论，为避免展示错误信息已停止生成界面，请调整展示内容后重试",
                rule="classifier_unavailable",
                code="CLASSIFIER_INVALID_DECISION",
                source="classifier_unavailable",
                classifier=classifier or self._classifier_identifier(),
                rule_tier="hard_deny",
                source_tool_call_ids=source_ids,
            )
        )

    def _classifier_identifier(self) -> str | None:
        name = getattr(self._classifier, "model_name", None)
        return name if isinstance(name, str) and name else None

    def _finalize(self, outcome: PresentationOutcome) -> PresentationOutcome:
        changes: dict[str, Any] = {}
        reason = self._reason_policy.sanitize(outcome.reason, outcome.decision)
        if reason != outcome.reason:
            changes["reason"] = reason
        if self._rules_config is not None:
            changes["rules_version"] = self._rules_config.version
            changes["rules_source"] = self._rules_config.source
        if not changes:
            return outcome
        return replace(outcome, **changes)

    def _invalid_envelope(self) -> PresentationOutcome:
        return self._finalize(
            PresentationOutcome(
                decision=PresentationDecision.DENY,
                reason="界面描述格式无效：缺少或包含不支持的字段",
                rule="interface_envelope",
                code="INVALID_INTERFACE_ENVELOPE",
                source="rules",
                rule_tier="hard_deny",
            )
        )
