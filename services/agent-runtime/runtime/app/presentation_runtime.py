from __future__ import annotations

from collections.abc import Sequence

from runtime.app.interface_library import InterfaceLibrary
from runtime.app.presentation import (
    BannedTermRule,
    ConformerCoordinateRule,
    DeterministicPresentationRules,
    FreeViewForbiddenRule,
    InterfaceEnvelopeRule,
    InterfaceSpec,
    MessageSurfaceRule,
    NonDeterministicFunctionRule,
    PlanningReportSourceRule,
    PresentationClassifier,
    PresentationGate,
    PresentationReasonGuard,
    PresentationRule,
    PresentationRules,
    PresentationRuleSet,
    ProgramDowngradeRule,
    ReadOnlyStatementRule,
    RootComponentRule,
    SourceAnnotationRule,
    SourceToolResultReader,
    SymbolWhitelistRule,
)
from runtime.app.presentation_rules import PresentationRulesConfigLoader


class PresentationGateFactory:
    """Composition-root factory wiring the presentation gate from a loaded spec.

    The inner presentation package holds no file I/O and constructs no concrete
    adapters; this outer factory supplies the whitelist, the ordered rule sets,
    the business-copy guard and the optional classifier.
    """

    def __init__(self, spec: InterfaceSpec) -> None:
        self._spec = spec
        self._descriptor_rules: tuple[PresentationRule, ...] = (
            InterfaceEnvelopeRule(),
            MessageSurfaceRule(),
            FreeViewForbiddenRule(),
            SourceAnnotationRule(),
            ReadOnlyStatementRule(),
            NonDeterministicFunctionRule(),
            SymbolWhitelistRule(),
            BannedTermRule(),
            RootComponentRule(),
            ProgramDowngradeRule(),
        )

    @classmethod
    def default(cls) -> PresentationGateFactory:
        return cls(InterfaceLibrary.default())

    def build(
        self,
        *,
        classifier: PresentationClassifier | None = None,
        timeout_seconds: float = 15.0,
        source_reader: SourceToolResultReader | None = None,
        rules_config: PresentationRules | None = None,
        source_rules: Sequence[PresentationRule] | None = None,
    ) -> PresentationGate:
        source_rule_items = (
            tuple(source_rules)
            if source_rules is not None
            else (ConformerCoordinateRule(), PlanningReportSourceRule())
        )
        resolved_rules = (
            rules_config if rules_config is not None else PresentationRulesConfigLoader().load()
        )
        source_ruleset: PresentationRuleSet = DeterministicPresentationRules(
            self._spec, source_rule_items
        )
        return PresentationGate(
            spec=self._spec,
            rules=DeterministicPresentationRules(self._spec, self._descriptor_rules),
            reason_policy=PresentationReasonGuard(self._spec.banned_terms),
            classifier=classifier,
            classifier_timeout_seconds=timeout_seconds,
            source_reader=source_reader,
            rules_config=resolved_rules,
            source_rules=source_ruleset,
        )
