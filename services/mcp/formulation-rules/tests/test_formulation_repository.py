from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from uuid import UUID

from formulation.application.formulation.seed import SeedFormulation

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")
TENANT_B = UUID("0190f000-0000-7000-8000-0000000000a2")
SEED_DIR = Path(__file__).resolve().parents[1] / "src" / "formulation" / "seed"


class TestFormulationRepository:
    """Formulation rules PostgreSQL repository behavior."""

    async def test_migration_creates_schema_and_ping(self, repository) -> None:
        assert await repository.ping() is True
        assert await repository.list_active_rules(TENANT_A) == []
        assert await repository.list_formulations(TENANT_A) == []

    async def test_seed_is_idempotent_and_tenant_scoped(self, repository) -> None:
        use_case = SeedFormulation(repository)
        first = await use_case.execute(
            TENANT_A, SEED_DIR / "rules.json", SEED_DIR / "formulations.json"
        )
        assert first.imported_rules == 10
        assert first.imported_formulations == 3
        second = await use_case.execute(
            TENANT_A, SEED_DIR / "rules.json", SEED_DIR / "formulations.json"
        )
        assert second.imported_rules == 10
        assert second.imported_formulations == 3
        rules = await repository.list_active_rules(TENANT_A)
        assert len(rules) == 10
        assert [rule.rule_key for rule in rules] == sorted(rule.rule_key for rule in rules)
        formulations = await repository.list_formulations(TENANT_A)
        assert len(formulations) == 3
        assert {item.name for item in formulations} == {
            "高镍三元电解液基准配方",
            "高压钴酸锂电解液配方",
            "低温磷酸铁锂电解液配方",
        }
        assert await repository.list_active_rules(TENANT_B) == []
        assert await repository.list_formulations(TENANT_B) == []

    async def test_upsert_rule_updates_existing_row_by_rule_key(self, repository) -> None:
        use_case = SeedFormulation(repository)
        await use_case.execute(TENANT_A, SEED_DIR / "rules.json", SEED_DIR / "formulations.json")
        rules = await repository.list_active_rules(TENANT_A)
        target = next(rule for rule in rules if rule.rule_key == "ratio.sum")
        updated = replace(target, description="更新后的配比之和规则", active=False)
        assert await repository.upsert_rules(TENANT_A, [updated]) == 1
        active = await repository.list_active_rules(TENANT_A)
        assert all(rule.rule_key != "ratio.sum" for rule in active)
        all_rules = await repository.list_active_rules(TENANT_A)
        assert len(all_rules) == 9
