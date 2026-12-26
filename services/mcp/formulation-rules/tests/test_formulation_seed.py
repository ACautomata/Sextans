from __future__ import annotations

from pathlib import Path
from uuid import UUID

from formulation.application.formulation.model import (
    FormulationValidation,
    RuleExpressionFactory,
)
from formulation.application.formulation.seed import SeedDataLoader
from sextans.contracts import FormulationComponentInput

SEED_DIR = Path(__file__).resolve().parents[1] / "src" / "formulation" / "seed"
TENANT = UUID("0190f000-0000-7000-8000-0000000000a1")


class TestFormulationSeed:
    """Formulation seed rules and formulations behavior."""

    def test_seed_rules_cover_required_categories_and_parse(self) -> None:
        rules = SeedDataLoader.load_rules(SEED_DIR / "rules.json", TENANT)
        keys = [rule.rule_key for rule in rules]
        assert len(keys) == len(set(keys))
        categories = {rule.category for rule in rules}
        assert {"compatibility", "safety", "cost", "regulatory"} <= categories
        assert all(rule.description.strip() for rule in rules)
        assert all(rule.active for rule in rules)
        severities = {rule.severity.value for rule in rules}
        assert severities == {"error", "warning"}
        for rule in rules:
            RuleExpressionFactory.parse(rule.expression)

    def test_seed_formulations_are_valid_and_pass_all_seed_rules(self) -> None:
        rules = SeedDataLoader.load_rules(SEED_DIR / "rules.json", TENANT)
        formulations = SeedDataLoader.load_formulations(SEED_DIR / "formulations.json", TENANT)
        assert len(formulations) >= 3
        assert len({formulation.name for formulation in formulations}) == len(formulations)
        for formulation in formulations:
            assert formulation.components
            total = sum(component.ratio for component in formulation.components)
            assert abs(total - 1.0) < 0.02
            validation = FormulationValidation(
                tuple(
                    rule.evaluate(formulation.components, formulation.process_params)
                    for rule in rules
                )
            )
            assert validation.passed is True, formulation.name
            assert validation.to_report().errors == 0

    def test_seed_rules_reject_a_known_bad_formulation(self) -> None:
        rules = SeedDataLoader.load_rules(SEED_DIR / "rules.json", TENANT)
        bad = [
            FormulationComponentInput(name="碳酸丙烯酯", role="solvent", ratio=0.30),
            FormulationComponentInput(name="全氟辛酸", role="additive", ratio=0.20),
            FormulationComponentInput(name="氟代碳酸乙烯酯", role="additive", ratio=0.10),
        ]
        validation = FormulationValidation(
            tuple(rule.evaluate(bad, {"water_content_ppm": 50}) for rule in rules)
        )
        failed = {
            finding.rule_key for finding in validation.to_report().findings if not finding.passed
        }
        assert "ratio.sum" in failed
        assert "compatibility.pc_limit" in failed
        assert "safety.additive_limit" in failed
        assert "safety.water_content_max" in failed
        assert "regulatory.forbidden_substance" in failed
        assert "regulatory.lithium_salt_required" in failed
        assert "compatibility.fec_pc_pair" in failed
        assert validation.passed is False
