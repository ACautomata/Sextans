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
    PresentationRuleSet,
    PresentationViolation,
)

logger = logging.getLogger(__name__)


class PresentationGate:
    """Deterministic presentation rules followed by an optional pluggable classifier.

    Every dependency (spec, ordered rule set, reason policy and classifier) is
    injected by the composition root; the gate performs no I/O and constructs no
    concrete adapters. Deterministic rules always run first and deny invalid
    envelopes, oversized programs, forbidden statements, non-deterministic
    functions, symbols outside the build-time whitelist, banned terminology,
    missing roots, unbound detail surfaces and missing authoritative records
    without calling the classifier. The classifier can allow, downgrade or deny.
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
    ) -> None:
        self._spec = spec
        self._rules = rules
        self._context_rules = context_rules
        self._reason_policy = reason_policy
        self._classifier = classifier
        self._classifier_timeout_seconds = classifier_timeout_seconds

    @property
    def spec(self) -> InterfaceSpec:
        return self._spec

    def deterministic_allow(self) -> PresentationOutcome:
        return self._finalize(
            PresentationOutcome(
                decision=PresentationDecision.ALLOW,
                reason="界面描述符合受控组件与确定性要求",
                rule="presentation_rules",
                source="rules",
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
                    )
                )
        if not isinstance(raw_descriptor, dict):
            return None, self._invalid_envelope()
        try:
            validated = GenerateInterfaceInput.model_validate(args)
        except ValidationError:
            return None, self._invalid_envelope()
        descriptor = validated.descriptor
        violation = await self._rules.first_violation(
            descriptor, PresentationRuleContext(spec=self._spec, presentation=context)
        )
        if violation is not None:
            return descriptor, self._outcome_from_violation(violation)
        return descriptor, None

    def _outcome_from_violation(self, violation: PresentationViolation) -> PresentationOutcome:
        return self._finalize(
            PresentationOutcome(
                decision=violation.decision,
                reason=violation.message,
                rule=violation.rule,
                code=violation.code,
                source="rules",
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
            return descriptor, self._outcome_from_violation(violation)
        return descriptor, None

    async def review(
        self, args: Any, context: PresentationContext
    ) -> tuple[InterfaceDescriptor | None, PresentationOutcome]:
        descriptor, deterministic = await self.recheck(args, context)
        if deterministic is not None:
            return descriptor, deterministic
        assert descriptor is not None
        if self._classifier is None:
            return descriptor, self.deterministic_allow()
        try:
            verdict = await self._classify_with_timeout(descriptor, context)
        except TimeoutError:
            logger.warning(
                "presentation classifier timed out for session %s", context.session_id
            )
            return descriptor, self._finalize(
                PresentationOutcome(
                    decision=PresentationDecision.DOWNGRADE,
                    reason="自动呈现审核超时，已降级为文字说明",
                    rule="classifier_unavailable",
                    code="CLASSIFIER_TIMEOUT",
                    source="classifier_unavailable",
                )
            )
        except Exception:
            logger.exception(
                "presentation classifier failed for session %s", context.session_id
            )
            return descriptor, self._finalize(
                PresentationOutcome(
                    decision=PresentationDecision.DOWNGRADE,
                    reason="自动呈现审核暂不可用，已降级为文字说明",
                    rule="classifier_unavailable",
                    code="CLASSIFIER_UNAVAILABLE",
                    source="classifier_unavailable",
                )
            )
        return descriptor, self._from_verdict(verdict)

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

    def _from_verdict(self, verdict: PresentationOutcome) -> PresentationOutcome:
        decision = verdict.decision
        if decision not in (
            PresentationDecision.ALLOW,
            PresentationDecision.DOWNGRADE,
            PresentationDecision.DENY,
        ):
            decision = PresentationDecision.DOWNGRADE
        reason = verdict.reason or self._reason_policy.default_reason(decision)
        return self._finalize(
            PresentationOutcome(
                decision=decision,
                reason=reason,
                rule=verdict.rule or "presentation_classifier",
                code=verdict.code,
                source=verdict.source or "classifier",
                classifier=verdict.classifier,
            )
        )

    def _finalize(self, outcome: PresentationOutcome) -> PresentationOutcome:
        reason = self._reason_policy.sanitize(outcome.reason, outcome.decision)
        if reason == outcome.reason:
            return outcome
        return replace(outcome, reason=reason)

    def _invalid_envelope(self) -> PresentationOutcome:
        return self._finalize(
            PresentationOutcome(
                decision=PresentationDecision.DENY,
                reason="界面描述格式无效：缺少或包含不支持的字段",
                rule="interface_envelope",
                code="INVALID_INTERFACE_ENVELOPE",
                source="rules",
            )
        )
