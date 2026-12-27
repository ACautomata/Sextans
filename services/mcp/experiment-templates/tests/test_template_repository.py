from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from uuid import UUID

from templates.application.template.seed import SeedTemplates

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000c1")
TENANT_B = UUID("0190f000-0000-7000-8000-0000000000c2")
SEED_DIR = Path(__file__).resolve().parents[1] / "src" / "templates" / "seed" / "templates"


class TestTemplateRepository:
    """Experiment template PostgreSQL repository behavior."""

    async def test_migration_creates_schema_and_ping(self, repository) -> None:
        assert await repository.ping() is True
        assert await repository.list_templates(TENANT_A) == []
        assert (
            await repository.get_latest_active_template(TENANT_A, "electrolyte_preparation") is None
        )

    async def test_seed_is_idempotent_and_tenant_scoped(self, repository) -> None:
        use_case = SeedTemplates(repository)
        first = await use_case.execute(TENANT_A, SEED_DIR)
        assert first.imported == 3
        second = await use_case.execute(TENANT_A, SEED_DIR)
        assert second.imported == 3
        templates = await repository.list_templates(TENANT_A)
        assert [(t.name, t.version) for t in templates] == [
            ("electrode_slurry_preparation", 1),
            ("electrolyte_preparation", 1),
            ("electrolyte_preparation", 2),
        ]
        assert await repository.list_templates(TENANT_B) == []
        latest = await repository.get_latest_active_template(TENANT_A, "electrolyte_preparation")
        assert latest is not None
        assert latest.version == 2
        pinned = await repository.get_active_template(TENANT_A, "electrolyte_preparation", 1)
        assert pinned is not None
        assert pinned.version == 1

    async def test_inactive_latest_version_falls_back_to_previous_active(self, repository) -> None:
        await SeedTemplates(repository).execute(TENANT_A, SEED_DIR)
        v2 = await repository.get_active_template(TENANT_A, "electrolyte_preparation", 2)
        assert v2 is not None
        await repository.upsert_templates(TENANT_A, [replace(v2, active=False)])
        latest = await repository.get_latest_active_template(TENANT_A, "electrolyte_preparation")
        assert latest is not None
        assert latest.version == 1
        assert await repository.get_active_template(TENANT_A, "electrolyte_preparation", 2) is None

    async def test_upsert_updates_description_and_body_by_tenant_name_version(
        self, repository
    ) -> None:
        await SeedTemplates(repository).execute(TENANT_A, SEED_DIR)
        v1 = await repository.get_active_template(TENANT_A, "electrolyte_preparation", 1)
        assert v1 is not None
        updated = replace(v1, description="更新后的描述", body={**v1.body, "title": "更新后的标题"})
        assert await repository.upsert_templates(TENANT_A, [updated]) == 1
        reloaded = await repository.get_active_template(TENANT_A, "electrolyte_preparation", 1)
        assert reloaded is not None
        assert reloaded.description == "更新后的描述"
        assert reloaded.display_name() == "更新后的标题"
        assert len(await repository.list_templates(TENANT_A)) == 3
