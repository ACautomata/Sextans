from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest
from compound.application.compound.model import Compound, CompoundSearchCriteria

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")
TENANT_B = UUID("0190f000-0000-7000-8000-0000000000a2")

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class TestCompoundRepository:
    """Compound library PostgreSQL repository behavior."""

    def make_compound(
        self,
        tenant_id: UUID = TENANT_A,
        *,
        name: str = "1,3-丙烷磺酸内酯",
        cas_number: str | None = "1120-71-4",
        smiles: str | None = "O=S1(=O)CCCO1",
        compound_id: str = "0190f000-0000-7000-8000-0000000000c1",
    ) -> Compound:
        return Compound(
            id=UUID(compound_id),
            tenant_id=tenant_id,
            name=name,
            cas_number=cas_number,
            smiles=smiles,
            molecular_formula="C3H6O3S",
            molecular_weight=122.14,
            properties={"homo_ev": -6.8},
            source="seed",
            created_at=NOW,
        )

    async def test_migration_creates_schema_table_and_upsert_roundtrip(self, repository) -> None:
        assert await repository.ping() is True
        inserted = await repository.upsert_many(TENANT_A, [self.make_compound()])
        assert inserted == 1
        criteria = CompoundSearchCriteria.from_request("丙烷", None, 10)
        found = await repository.search(TENANT_A, criteria)
        assert [c.name for c in found] == ["1,3-丙烷磺酸内酯"]
        loaded = await repository.get(TENANT_A, UUID("0190f000-0000-7000-8000-0000000000c1"))
        assert loaded is not None
        assert loaded.properties == {"homo_ev": -6.8}
        assert loaded.molecular_weight == pytest.approx(122.14)

    async def test_search_matches_cas_smiles_formula_and_id(self, repository) -> None:
        await repository.upsert_many(TENANT_A, [self.make_compound()])
        for query in (
            "1120-71-4",
            "O=S1(=O)CCCO1",
            "C3H6O3S",
            "0190f000-0000-7000-8000-0000000000c1",
        ):
            criteria = CompoundSearchCriteria.from_request(query, None, 10)
            found = await repository.search(TENANT_A, criteria)
            assert len(found) == 1, query

    async def test_tenant_isolation_hides_other_tenants_compounds(self, repository) -> None:
        await repository.upsert_many(TENANT_A, [self.make_compound(TENANT_A)])
        criteria = CompoundSearchCriteria.from_request("丙烷", None, 10)
        assert await repository.search(TENANT_B, criteria) == []
        assert await repository.get(TENANT_B, UUID("0190f000-0000-7000-8000-0000000000c1")) is None

    async def test_upsert_by_cas_number_updates_existing_row(self, repository) -> None:
        await repository.upsert_many(TENANT_A, [self.make_compound()])
        updated = self.make_compound(
            name="1,3-丙烷磺酸内酯（更新）",
            compound_id="0190f000-0000-7000-8000-0000000000c9",
        )
        assert await repository.upsert_many(TENANT_A, [updated]) == 1
        criteria = CompoundSearchCriteria.from_request("丙烷", None, 10)
        found = await repository.search(TENANT_A, criteria)
        assert len(found) == 1
        assert found[0].name == "1,3-丙烷磺酸内酯（更新）"
        assert found[0].id == UUID("0190f000-0000-7000-8000-0000000000c1")

    async def test_like_wildcards_in_query_are_escaped(self, repository) -> None:
        await repository.upsert_many(TENANT_A, [self.make_compound()])
        criteria = CompoundSearchCriteria.from_request("%", None, 10)
        assert await repository.search(TENANT_A, criteria) == []
