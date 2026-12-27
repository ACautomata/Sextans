from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest
from formulation.application.formulation.model import (
    Formulation,
    FormulationCandidate,
    FormulationRule,
    FormulationSpec,
    FormulationValidation,
    InvalidFormulationQuery,
    InvalidRuleExpression,
    RuleExpressionFactory,
    RuleOutcome,
    ValidateFormulationRequest,
)
from sextans.contracts import (
    FormulationComponentInput,
    FormulationValidationReport,
    RuleSeverity,
    ValidationFinding,
)

TENANT = UUID("0190f000-0000-7000-8000-0000000000a1")
NOW = datetime(2026, 1, 1, tzinfo=UTC)


class TestFormulationDomain:
    """Formulation rule evaluation and validation domain behavior."""

    def component(self, name: str, role: str, ratio: float) -> FormulationComponentInput:
        return FormulationComponentInput(name=name, role=role, ratio=ratio)

    def make_rule(
        self,
        rule_key: str,
        expression: dict,
        severity: str = "error",
    ) -> FormulationRule:
        return FormulationRule(
            id=UUID("0190f000-0000-7000-9000-000000000001"),
            tenant_id=TENANT,
            rule_key=rule_key,
            description=f"规则 {rule_key}",
            expression=expression,
            severity=RuleSeverity(severity),
            active=True,
            created_at=NOW,
        )

    def evaluate(self, rule: FormulationRule, components, process_params=None) -> RuleOutcome:
        return rule.evaluate_outcome(components, process_params or {})

    def base_components(self) -> list[FormulationComponentInput]:
        return [
            self.component("碳酸乙烯酯", "solvent", 0.30),
            self.component("碳酸甲乙酯", "solvent", 0.45),
            self.component("氟代碳酸乙烯酯", "additive", 0.05),
            self.component("六氟磷酸锂", "lithium_salt", 0.20),
        ]

    def test_ratio_sum_rule_checks_total_ratio_within_tolerance(self) -> None:
        rule = self.make_rule("ratio.sum", {"type": "ratio_sum", "min": 0.98, "max": 1.02})
        assert rule.category == "ratio"
        passed = self.evaluate(rule, self.base_components())
        assert passed.passed is True
        assert "1.00" in passed.message
        failed = self.evaluate(rule, [self.component("碳酸乙烯酯", "solvent", 0.5)])
        assert failed.passed is False
        assert "0.50" in failed.message

    def test_component_limit_rule_caps_matching_component_ratio(self) -> None:
        rule = self.make_rule(
            "compatibility.pc_limit",
            {"type": "component_limit", "selector": {"name_contains": "碳酸丙烯酯"}, "max": 0.20},
        )
        assert rule.category == "compatibility"
        assert self.evaluate(rule, self.base_components()).passed is True
        too_much = [*self.base_components(), self.component("碳酸丙烯酯", "solvent", 0.25)]
        outcome = self.evaluate(rule, too_much)
        assert outcome.passed is False
        assert "碳酸丙烯酯" in outcome.message
        assert "0.25" in outcome.message

    def test_component_ratio_rule_sums_components_matching_role(self) -> None:
        rule = self.make_rule(
            "safety.additive_limit",
            {"type": "component_ratio", "selector": {"role": "additive"}, "min": 0, "max": 0.10},
        )
        assert self.evaluate(rule, self.base_components()).passed is True
        too_much = [
            self.component("碳酸乙烯酯", "solvent", 0.70),
            self.component("氟代碳酸乙烯酯", "additive", 0.06),
            self.component("碳酸亚乙烯酯", "additive", 0.06),
            self.component("六氟磷酸锂", "lithium_salt", 0.18),
        ]
        outcome = self.evaluate(rule, too_much)
        assert outcome.passed is False
        assert "0.12" in outcome.message

    def test_component_presence_rule_requires_minimum_count(self) -> None:
        rule = self.make_rule(
            "regulatory.lithium_salt_required",
            {"type": "component_presence", "selector": {"role": "lithium_salt"}, "min_count": 1},
        )
        assert self.evaluate(rule, self.base_components()).passed is True
        missing = [self.component("碳酸乙烯酯", "solvent", 1.0)]
        outcome = self.evaluate(rule, missing)
        assert outcome.passed is False
        assert "至少" in outcome.message

    def test_forbidden_component_rule_rejects_any_match(self) -> None:
        rule = self.make_rule(
            "regulatory.forbidden_substance",
            {
                "type": "forbidden_component",
                "selector": {"name_contains_any": ["PFOA", "全氟辛酸", "石棉"]},
            },
        )
        assert self.evaluate(rule, self.base_components()).passed is True
        outcome = self.evaluate(
            rule, [*self.base_components(), self.component("全氟辛酸", "additive", 0.01)]
        )
        assert outcome.passed is False
        assert "全氟辛酸" in outcome.message

    def test_process_param_range_rule_handles_required_and_optional_params(self) -> None:
        required = self.make_rule(
            "safety.water_content_max",
            {
                "type": "process_param_range",
                "param": "water_content_ppm",
                "min": 0,
                "max": 20,
                "required": True,
            },
        )
        satisfied = self.evaluate(required, self.base_components(), {"water_content_ppm": 12})
        assert satisfied.passed is True
        assert satisfied.applicable is True
        too_wet = self.evaluate(required, self.base_components(), {"water_content_ppm": 35})
        assert too_wet.passed is False
        assert too_wet.applicable is True
        assert "35" in too_wet.message
        missing = self.evaluate(required, self.base_components(), {})
        assert missing.passed is False
        assert missing.applicable is False
        assert "water_content_ppm" in missing.message

        optional = self.make_rule(
            "safety.flash_point_min",
            {"type": "process_param_range", "param": "flash_point_c", "min": 25},
        )
        skipped = self.evaluate(optional, self.base_components(), {})
        assert skipped.passed is True
        assert skipped.applicable is False
        assert "未提供" in skipped.message
        low = self.evaluate(optional, self.base_components(), {"flash_point_c": 10})
        assert low.passed is False
        assert low.applicable is True
        present = self.evaluate(optional, self.base_components(), {"flash_point_c": 30})
        assert present.passed is True
        assert present.applicable is True

    def test_incompatible_pair_rule_fails_when_both_selectors_present(self) -> None:
        rule = self.make_rule(
            "compatibility.fec_pc_pair",
            {
                "type": "incompatible_pair",
                "left": {"name_contains": "氟代碳酸乙烯酯"},
                "right": {"name_contains": "碳酸丙烯酯"},
            },
            severity="warning",
        )
        assert self.evaluate(rule, self.base_components()).passed is True
        both = [*self.base_components(), self.component("碳酸丙烯酯", "solvent", 0.05)]
        outcome = self.evaluate(rule, both)
        assert outcome.passed is False
        assert "氟代碳酸乙烯酯" in outcome.message
        assert "碳酸丙烯酯" in outcome.message

    def test_rule_expression_factory_rejects_unknown_and_malformed_expressions(self) -> None:
        with pytest.raises(InvalidRuleExpression):
            RuleExpressionFactory.parse({"type": "does_not_exist"})
        with pytest.raises(InvalidRuleExpression):
            RuleExpressionFactory.parse({"type": "ratio_sum", "min": 1.0})
        with pytest.raises(InvalidRuleExpression):
            RuleExpressionFactory.parse({"type": "component_limit", "selector": {}, "max": 0.2})
        with pytest.raises(InvalidRuleExpression):
            RuleExpressionFactory.parse(
                {"type": "process_param_range", "param": "x", "min": 5, "max": 1}
            )
        with pytest.raises(InvalidRuleExpression):
            RuleExpressionFactory.parse({"type": "component_presence", "selector": {"role": "x"}})
        with pytest.raises(InvalidRuleExpression):
            RuleExpressionFactory.parse("not-an-object")

    def test_validation_report_counts_errors_and_warnings_and_only_errors_fail(self) -> None:
        findings = (
            ValidationFinding(
                rule_key="ratio.sum",
                description="配比之和",
                category="ratio",
                severity=RuleSeverity.ERROR,
                passed=True,
                message="通过",
            ),
            ValidationFinding(
                rule_key="cost.solvent_ratio_min",
                description="溶剂配比",
                category="cost",
                severity=RuleSeverity.WARNING,
                passed=False,
                message="偏低",
            ),
        )
        validation = FormulationValidation(findings)
        assert validation.passed is True
        report = validation.to_report()
        assert report.passed is True
        assert report.rules_checked == 2
        assert report.errors == 0
        assert report.warnings == 1

        failed = FormulationValidation(
            (
                *findings,
                ValidationFinding(
                    rule_key="safety.additive_limit",
                    description="添加剂上限",
                    category="safety",
                    severity=RuleSeverity.ERROR,
                    passed=False,
                    message="超标",
                ),
            )
        )
        assert failed.passed is False
        assert failed.to_report().errors == 1

    def test_candidate_builds_formulation_candidates_artifact_card_only_when_passed(self) -> None:
        report = FormulationValidationReport(passed=True, rules_checked=3)
        candidate = FormulationCandidate(
            name="高镍三元电解液候选配方 A",
            components=tuple(self.base_components()),
            process_params={"temperature_c": 45, "water_content_ppm": 12},
            validation=FormulationValidation(()),
        )
        card = candidate.to_artifact_card()
        assert card is not None
        assert card.artifact_type.value == "formulation_candidates"
        assert card.title == "候选配方：高镍三元电解液候选配方 A"
        record = card.payload["candidates"][0]
        assert record["name"] == "高镍三元电解液候选配方 A"
        assert record["components"][0]["ratio"] == 0.3
        assert record["process_params"]["temperature_c"] == 45
        assert record["validation_report"]["passed"] is True

        unnamed = FormulationCandidate(
            name="候选配方",
            components=tuple(self.base_components()),
            process_params={},
            validation=FormulationValidation(()),
        )
        assert unnamed.to_artifact_card().title == "候选配方（1 个）"

        failing = FormulationCandidate(
            name="失败配方",
            components=tuple(self.base_components()),
            process_params={},
            validation=FormulationValidation(
                (
                    ValidationFinding(
                        rule_key="ratio.sum",
                        description="配比之和",
                        category="ratio",
                        severity=RuleSeverity.ERROR,
                        passed=False,
                        message="不满足",
                    ),
                )
            ),
        )
        assert failing.to_artifact_card() is None
        assert report.passed is True

    def make_formulation(self) -> Formulation:
        return Formulation(
            id=UUID("0190f000-0000-7000-9000-000000000011"),
            tenant_id=TENANT,
            name="高镍三元电解液基准配方",
            components=tuple(self.base_components()),
            spec={"process_params": {"temperature_c": 45, "water_content_ppm": 12}},
            source="seed",
            created_at=NOW,
        )

    def test_similarity_scores_component_overlap_and_process_params(self) -> None:
        formulation = self.make_formulation()
        identical = FormulationSpec(
            components=self.base_components(),
            process_params={"temperature_c": 45, "water_content_ppm": 12},
        )
        match = formulation.similarity_to(identical)
        assert match.score == pytest.approx(1.0)
        assert "共享 4 个组分" in match.reason
        assert "temperature_c" in match.reason

        partial = FormulationSpec(
            components=[
                self.component("碳酸乙烯酯", "solvent", 0.30),
                self.component("碳酸二乙酯", "solvent", 0.50),
            ],
            process_params={"temperature_c": 40},
        )
        partial_match = formulation.similarity_to(partial)
        assert 0 < partial_match.score < 1
        assert "碳酸乙烯酯" in partial_match.reason

        unrelated = FormulationSpec(
            components=[self.component("水", "solvent", 1.0)],
            process_params={"temperature_c": 99},
        )
        assert formulation.similarity_to(unrelated).score == 0.0

        params_only = FormulationSpec(process_params={"water_content_ppm": 12})
        params_match = formulation.similarity_to(params_only)
        assert params_match.score == pytest.approx(1.0)
        assert "water_content_ppm" in params_match.reason

    def test_spec_validation_rejects_empty_or_malformed_input(self) -> None:
        with pytest.raises(InvalidFormulationQuery):
            FormulationSpec.from_request({"components": [], "process_params": {}})
        with pytest.raises(InvalidFormulationQuery):
            FormulationSpec.from_request({"components": [{"name": "x", "ratio": 2}]})
        with pytest.raises(InvalidFormulationQuery):
            FormulationSpec.from_request({"components": [], "process_params": {}, "x": 1})
        with pytest.raises(InvalidFormulationQuery):
            ValidateFormulationRequest.from_request([])
        with pytest.raises(InvalidFormulationQuery):
            ValidateFormulationRequest.from_request([{"name": "x", "ratio": 2}])
        with pytest.raises(InvalidFormulationQuery):
            ValidateFormulationRequest.from_request([{"name": "x", "ratio": 1.0}], name="   ")
