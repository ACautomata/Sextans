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

logger = logging.getLogger(__name__)

VALID_RULE_TIERS = frozenset({"hard_deny", "soft_deny", "allow"})


class PresentationGate:
    """Deterministic presentation rules followed by an optional pluggable classifier.

    Every dependency (spec, ordered rule set, reason policy and classifier) is
    injected by the composition root; the gate performs no I/O, imports no
    concrete rule classes and constructs no concrete adapters. Deterministic
    rules always run first and deny invalid envelopes, missing or malformed
    source annotations, oversized programs, forbidden statements,
    non-deterministic functions, symbols outside the build-time whitelist,
    banned terminology, missing roots and non-message surfaces without calling
    the classifier. The gate then fetches archived MCP source results through
    the injected SourceToolResultReader port (read-only); missing, truncated or
    unusable records and source-rule violations (e.g. conformer coordinates)
    deny hard before classification. ``recheck`` runs exactly those hard checks
    (deterministic rules plus archived-source checks) without invoking the LLM
    classifier, and is what human confirm/edit re-runs. The classifier can
    allow, downgrade or deny over the surviving interfaces. Classifier timeout,
    call failure, unparseable output or an invalid decision always fail closed
    to DENY (never allow or silently downgrade), recording the internal cause
    in ``code`` and ``source="classifier_unavailable"`` while keeping ``reason``
    in business Chinese.
    """

    def __init__(
        self,
        *,
        spec: InterfaceSpec,
        rules: PresentationRuleSet,
        reason_policy: PresentationReasonPolicy,
        classifier: PresentationClassifier | None = None,
        classifier_timeout_seconds: float = 15.0,
        source_reader: SourceToolResultReader | None = None,
        rules_config: PresentationRules | None = None,
        source_rules: PresentationRuleSet | None = None,
    ) -> None:
        self._spec = spec
        self._rules = rules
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
        return self.finalize(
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
                return None, self.finalize(
                    PresentationOutcome(
                        decision=PresentationDecision.DENY,
                        reason=f"界面程序超过长度上限（最多 {self._spec.program_max_chars} 字符）",
                        rule="interface_size",
                        code="INTERFACE_TOO_LARGE",
                        source="rules",
                        rule_tier="hard_deny",
                        source_tool_call_ids=self._raw_source_ids(raw_descriptor),
                    )
                )
        if not isinstance(raw_descriptor, dict):
            return None, self._invalid_envelope()
        try:
            validated = GenerateInterfaceInput.model_validate(args)
        except ValidationError:
            return await self._invalid_envelope_check(raw_descriptor, context)
        descriptor = validated.descriptor
        violation = await self._rules.first_violation(
            descriptor, PresentationRuleContext(spec=self._spec, presentation=context)
        )
        if violation is not None:
            return descriptor, self._outcome_from_violation(
                violation, descriptor.source_tool_call_ids
            )
        return descriptor, None

    async def _invalid_envelope_check(
        self, raw_descriptor: dict[str, Any], context: PresentationContext
    ) -> tuple[InterfaceDescriptor | None, PresentationOutcome]:
        """Delegates contract-invalid envelopes to the injected rule set via the protocol.

        ``InterfaceDescriptor`` (unlike the new-interface tool input contract)
        still parses legacy/archivable surface values, so injected rules such as
        the message-surface rule can express their own violation polymorphically
        without the gate knowing concrete rule classes.
        """
        try:
            candidate = InterfaceDescriptor.model_validate(raw_descriptor)
        except ValidationError:
            return None, self._invalid_envelope(self._raw_source_ids(raw_descriptor))
        violation = await self._rules.first_violation(
            candidate, PresentationRuleContext(spec=self._spec, presentation=context)
        )
        if violation is not None:
            return candidate, self._outcome_from_violation(
                violation, candidate.source_tool_call_ids
            )
        return None, self._invalid_envelope(candidate.source_tool_call_ids)

    def _raw_source_ids(self, raw_descriptor: Any) -> tuple[str, ...]:
        if not isinstance(raw_descriptor, dict):
            return ()
        raw_ids = raw_descriptor.get("source_tool_call_ids")
        if not isinstance(raw_ids, list):
            return ()
        return tuple(item for item in raw_ids if isinstance(item, str) and item)

    def _outcome_from_violation(
        self,
        violation: PresentationViolation,
        source_ids: list[str] | tuple[str, ...] | None = None,
    ) -> PresentationOutcome:
        return self.finalize(
            PresentationOutcome(
                decision=violation.decision,
                reason=violation.message,
                rule=violation.rule,
                code=violation.code,
                source="rules",
                source_tool_call_ids=tuple(source_ids or ()),
            )
        )

    async def recheck(
        self, args: Any, context: PresentationContext
    ) -> tuple[InterfaceDescriptor | None, PresentationOutcome | None]:
        """Runs deterministic rules and archived-source hard checks without the classifier."""

        descriptor, deterministic = await self.evaluate(args, context)
        if deterministic is not None or descriptor is None:
            return descriptor, deterministic
        _enriched, source_outcome = await self._evaluate_sources(descriptor, context)
        return descriptor, source_outcome

    async def review(
        self, args: Any, context: PresentationContext
    ) -> tuple[InterfaceDescriptor | None, PresentationOutcome]:
        descriptor, deterministic = await self.evaluate(args, context)
        if deterministic is not None:
            return descriptor, deterministic
        assert descriptor is not None
        enriched_context, source_outcome = await self._evaluate_sources(descriptor, context)
        if source_outcome is not None or enriched_context is None:
            return descriptor, source_outcome or self.deterministic_allow()
        source_ids = tuple(descriptor.source_tool_call_ids)
        if self._classifier is None:
            return descriptor, self.deterministic_allow(source_ids)
        try:
            verdict = await self._classify_with_timeout(descriptor, enriched_context)
        except TimeoutError:
            logger.warning("presentation classifier timed out for session %s", context.session_id)
            return descriptor, self.finalize(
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
            return descriptor, self.finalize(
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

    async def _evaluate_sources(
        self, descriptor: InterfaceDescriptor, context: PresentationContext
    ) -> tuple[PresentationContext | None, PresentationOutcome | None]:
        source_ids = tuple(descriptor.source_tool_call_ids)
        source_results, source_failure = await self._load_source_results(descriptor, context)
        if source_failure is not None:
            return None, self.finalize(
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
                return None, self._outcome_from_violation(violation, source_ids)
        return enriched_context, None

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
            failure = result.failure()
            if failure is not None:
                code, message = failure
                return (), self._source_failure(code, message)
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
        return self.finalize(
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
        return self.finalize(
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

    def finalize(self, outcome: PresentationOutcome) -> PresentationOutcome:
        changes: dict[str, Any] = {}
        reason = self._reason_policy.sanitize(outcome.reason, outcome.decision)
        if reason != outcome.reason:
            changes["reason"] = reason
        if outcome.rule_tier not in VALID_RULE_TIERS:
            changes["rule_tier"] = self._default_rule_tier(outcome.decision)
        if not outcome.source:
            changes["source"] = "rules"
        if self._rules_config is not None:
            changes["rules_version"] = self._rules_config.version
            changes["rules_source"] = self._rules_config.source
        if not changes:
            return outcome
        return replace(outcome, **changes)

    def _default_rule_tier(self, decision: PresentationDecision) -> str:
        if decision is PresentationDecision.DENY:
            return "hard_deny"
        if decision is PresentationDecision.DOWNGRADE:
            return "soft_deny"
        return "allow"

    def _invalid_envelope(self, source_ids: tuple[str, ...] = ()) -> PresentationOutcome:
        return self.finalize(
            PresentationOutcome(
                decision=PresentationDecision.DENY,
                reason="界面描述格式无效：缺少或包含不支持的字段",
                rule="interface_envelope",
                code="INVALID_INTERFACE_ENVELOPE",
                source="rules",
                rule_tier="hard_deny",
                source_tool_call_ids=source_ids,
            )
        )
