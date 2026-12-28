from __future__ import annotations

from collections.abc import Sequence

from runtime.app.interface_library import InterfaceLibrary
from runtime.app.presentation import (
    AuthoritativeDataRule,
    AuthoritativeRecordQuery,
    BannedTermRule,
    ConformerCoordinateRule,
    DeterministicPresentationRules,
    FreeViewDataReferenceExtractor,
    FreeViewInlineDataRule,
    FreeViewRule,
    InterfaceEnvelopeRule,
    InterfaceSpec,
    NonDeterministicFunctionRule,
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
    SurfaceBindingRule,
    SymbolWhitelistRule,
)


class PresentationGateFactory:
    """Composition-root factory wiring the presentation gate from a loaded spec.

    The inner presentation package holds no file I/O and constructs no concrete
    adapters; this outer factory supplies the whitelist, the ordered rule sets,
    the business-copy guard and the optional classifier.
    """

    def __init__(self, spec: InterfaceSpec) -> None:
        self._spec = spec
        self._extractor = FreeViewDataReferenceExtractor(spec)
        self._descriptor_rules: tuple[PresentationRule, ...] = (
            InterfaceEnvelopeRule(),
            SourceAnnotationRule(),
            ReadOnlyStatementRule(),
            NonDeterministicFunctionRule(),
            SymbolWhitelistRule(),
            FreeViewRule(),
            FreeViewInlineDataRule(),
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
        data_rule: PresentationRule | None = None,
        surface_rule: PresentationRule | None = None,
        timeout_seconds: float = 15.0,
        source_reader: SourceToolResultReader | None = None,
        rules_config: PresentationRules | None = None,
        source_rules: Sequence[PresentationRule] | None = None,
    ) -> PresentationGate:
        context_rules: list[PresentationRule] = [
            surface_rule or SurfaceBindingRule(self._extractor)
        ]
        if data_rule is not None:
            context_rules.append(data_rule)
        source_rule_items = (
            tuple(source_rules) if source_rules is not None else (ConformerCoordinateRule(),)
        )
        source_ruleset: PresentationRuleSet = DeterministicPresentationRules(
            self._spec, source_rule_items
        )
        return PresentationGate(
            spec=self._spec,
            rules=DeterministicPresentationRules(self._spec, self._descriptor_rules),
            context_rules=DeterministicPresentationRules(self._spec, context_rules),
            reason_policy=PresentationReasonGuard(self._spec.banned_terms),
            classifier=classifier,
            classifier_timeout_seconds=timeout_seconds,
            source_reader=source_reader,
            rules_config=rules_config,
            source_rules=source_ruleset,
        )

    def authoritative_data_rule(self, records: AuthoritativeRecordQuery) -> AuthoritativeDataRule:
        return AuthoritativeDataRule(FreeViewDataReferenceExtractor(self._spec), records)
