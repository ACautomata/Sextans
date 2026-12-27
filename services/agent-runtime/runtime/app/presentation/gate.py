from __future__ import annotations

import logging
from typing import Any

from pydantic import ValidationError
from sextans.contracts import (
    GenerateInterfaceInput,
    InterfaceDescriptor,
    PresentationDecision,
)

from runtime.app.presentation.library import InterfaceLibrary, InterfaceSpec
from runtime.app.presentation.model import (
    PresentationClassifier,
    PresentationContext,
    PresentationOutcome,
)
from runtime.app.presentation.rules import DeterministicPresentationRules

logger = logging.getLogger(__name__)


class PresentationGate:
    """Deterministic presentation rules followed by an optional pluggable classifier.

    Deterministic rules always run first and deny invalid envelopes, oversized
    programs, forbidden statements, non-deterministic functions, symbols outside
    the build-time whitelist, banned terminology and missing roots without calling
    the classifier. The classifier (issue #150) can allow, downgrade or deny.
    """

    def __init__(
        self,
        spec: InterfaceSpec | None = None,
        classifier: PresentationClassifier | None = None,
        rules: DeterministicPresentationRules | None = None,
    ) -> None:
        self._spec = spec or InterfaceLibrary.default()
        self._rules = rules or DeterministicPresentationRules(self._spec)
        self._classifier = classifier

    @classmethod
    def default(cls) -> PresentationGate:
        return cls()

    @property
    def spec(self) -> InterfaceSpec:
        return self._spec

    def deterministic_allow(self) -> PresentationOutcome:
        return PresentationOutcome(
            decision=PresentationDecision.ALLOW,
            reason="界面描述符合受控组件与确定性要求",
            rule="presentation_rules",
        )

    def evaluate(self, args: Any) -> tuple[InterfaceDescriptor | None, PresentationOutcome | None]:
        """Returns (descriptor, None) when rules pass; (descriptor|None, deny) otherwise."""
        raw_descriptor = args.get("descriptor") if isinstance(args, dict) else None
        if isinstance(raw_descriptor, dict):
            program = raw_descriptor.get("program")
            if isinstance(program, str) and len(program) > self._spec.program_max_chars:
                return None, PresentationOutcome(
                    decision=PresentationDecision.DENY,
                    reason=f"界面程序超过长度上限（最多 {self._spec.program_max_chars} 字符）",
                    rule="interface_size",
                    code="INTERFACE_TOO_LARGE",
                )
        if not isinstance(raw_descriptor, dict):
            return None, self._invalid_envelope()
        try:
            validated = GenerateInterfaceInput.model_validate(args)
        except ValidationError:
            return None, self._invalid_envelope()
        descriptor = validated.descriptor
        violation = self._rules.first_violation(descriptor)
        if violation is not None:
            return descriptor, PresentationOutcome(
                decision=PresentationDecision.DENY,
                reason=violation.message,
                rule=violation.rule,
                code=violation.code,
            )
        return descriptor, None

    async def review(
        self, args: Any, context: PresentationContext
    ) -> tuple[InterfaceDescriptor | None, PresentationOutcome]:
        descriptor, denial = self.evaluate(args)
        if denial is not None:
            return descriptor, denial
        assert descriptor is not None
        if self._classifier is None:
            return descriptor, self.deterministic_allow()
        try:
            verdict = await self._classifier.classify(descriptor, context)
        except Exception:
            logger.exception(
                "presentation classifier failed for session %s", context.session_id
            )
            return descriptor, PresentationOutcome(
                decision=PresentationDecision.DOWNGRADE,
                reason="自动呈现审核暂不可用，已降级为文字说明",
                rule="classifier_unavailable",
                code="CLASSIFIER_UNAVAILABLE",
            )
        return descriptor, self._from_verdict(verdict)

    def _from_verdict(self, verdict: PresentationOutcome) -> PresentationOutcome:
        decision = verdict.decision
        if decision not in (
            PresentationDecision.ALLOW,
            PresentationDecision.DOWNGRADE,
            PresentationDecision.DENY,
        ):
            decision = PresentationDecision.DOWNGRADE
        reason = verdict.reason or {
            PresentationDecision.ALLOW: "符合当前展示范围",
            PresentationDecision.DOWNGRADE: "当前展示不适合完整渲染，已降级为文字说明",
            PresentationDecision.DENY: "该展示超出允许范围",
        }[decision]
        return PresentationOutcome(
            decision=decision,
            reason=reason,
            rule=verdict.rule or "presentation_classifier",
            code=verdict.code,
        )

    def _invalid_envelope(self) -> PresentationOutcome:
        return PresentationOutcome(
            decision=PresentationDecision.DENY,
            reason="界面描述格式无效：缺少或包含不支持的字段",
            rule="interface_envelope",
            code="INVALID_INTERFACE_ENVELOPE",
        )
