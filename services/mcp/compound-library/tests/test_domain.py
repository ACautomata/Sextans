from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest
from compound.application.compound.model import (
    Compound,
    CompoundSearchCriteria,
    InvalidCompoundQuery,
)
from compound.application.compound.use_case import GetCompound, SearchCompounds
from sextans.contracts import CompoundFilters, MCPErrorCode, NumericRange

TENANT = UUID("0190f000-0000-7000-8000-0000000000a1")
NOW = datetime(2026, 1, 1, tzinfo=UTC)


class FakeRepository:
    def __init__(self, compounds: list[Compound]) -> None:
        self.compounds = compounds

    async def search(self, tenant_id, criteria) -> list[Compound]:
        return [c for c in self.compounds if c.tenant_id == tenant_id]

    async def get(self, tenant_id, compound_id):
        return next(
            (c for c in self.compounds if c.tenant_id == tenant_id and c.id == compound_id),
            None,
        )

    async def upsert_many(self, tenant_id, compounds) -> int:
        return len(compounds)

    async def ping(self) -> bool:
        return True


class TestCompoundDomain:
    """Compound library domain, search and get use cases."""

    def make_compound(
        self,
        name: str = "1,3-丙烷磺酸内酯",
        *,
        cas_number: str | None = "1120-71-4",
        smiles: str | None = "O=S1(=O)CCCO1",
        formula: str | None = "C3H6O3S",
        weight: float | None = 122.14,
        properties: dict | None = None,
        source: str | None = "seed",
        compound_id: str = "0190f000-0000-7000-8000-0000000000c1",
    ) -> Compound:
        return Compound(
            id=UUID(compound_id),
            tenant_id=TENANT,
            name=name,
            cas_number=cas_number,
            smiles=smiles,
            molecular_formula=formula,
            molecular_weight=weight,
            properties=properties or {"homo_ev": -6.8, "lumo_ev": 0.4, "logp": -0.2},
            source=source,
            created_at=NOW,
        )

    def test_match_score_ranks_identifier_matches_above_text_matches(self) -> None:
        compound = self.make_compound()
        assert compound.match_score("1120-71-4") == 90
        assert compound.match_score("O=S1(=O)CCCO1") == 80
        assert compound.match_score("1,3-丙烷磺酸内酯") == 70
        assert compound.match_score("1,3-丙烷") == 60
        assert compound.match_score("磺酸内酯") == 50
        assert compound.match_score("C3H6O3S") == 30
        assert compound.match_score("不存在的化合物") == 0
        assert compound.match_score(str(compound.id)) == 100

    def test_satisfies_filters_by_weight_source_and_property_ranges(self) -> None:
        compound = self.make_compound()
        assert compound.satisfies(None)
        assert compound.satisfies(
            CompoundFilters(molecular_weight_min=100, molecular_weight_max=130)
        )
        assert not compound.satisfies(CompoundFilters(molecular_weight_min=130))
        assert not compound.satisfies(CompoundFilters(molecular_weight_max=100))
        assert compound.satisfies(CompoundFilters(source="SEED"))
        assert not compound.satisfies(CompoundFilters(source="lims"))
        assert compound.satisfies(
            CompoundFilters(property_ranges={"homo_ev": NumericRange(max=-6.0)})
        )
        assert not compound.satisfies(
            CompoundFilters(property_ranges={"homo_ev": NumericRange(min=-6.0)})
        )
        assert not compound.satisfies(
            CompoundFilters(property_ranges={"missing_property": NumericRange(min=0)})
        )

    def test_search_criteria_validates_input_into_contract_errors(self) -> None:
        criteria = CompoundSearchCriteria.from_request("成膜添加剂", None, 5)
        assert criteria.query == "成膜添加剂"
        assert criteria.top_k == 5
        with pytest.raises(InvalidCompoundQuery) as empty:
            CompoundSearchCriteria.from_request("", None, 10)
        assert empty.value.code == MCPErrorCode.INVALID_INPUT
        with pytest.raises(InvalidCompoundQuery):
            CompoundSearchCriteria.from_request("   ", None, 10)
        with pytest.raises(InvalidCompoundQuery):
            CompoundSearchCriteria.from_request("x", None, 0)
        with pytest.raises(InvalidCompoundQuery):
            CompoundSearchCriteria.from_request("x", None, 101)
        with pytest.raises(InvalidCompoundQuery):
            CompoundSearchCriteria.from_request("x", {"bogus": 1}, 10)
        with pytest.raises(InvalidCompoundQuery):
            CompoundSearchCriteria.from_request(
                "x", {"molecular_weight_min": 200, "molecular_weight_max": 100}, 10
            )
        with pytest.raises(InvalidCompoundQuery):
            CompoundSearchCriteria.from_request(
                "x", {"property_ranges": {"homo_ev": {"min": 1, "max": 0}}}, 10
            )

    async def test_search_ranks_truncates_and_reports_total(self) -> None:
        repo = FakeRepository(
            [
                self.make_compound(
                    "磺酸内酯 1,3-丙烷磺酸内酯衍生物",
                    cas_number="100-00-1",
                    compound_id="0190f000-0000-7000-8000-0000000000c1",
                ),
                self.make_compound(
                    "1,3-丙烷磺酸内酯",
                    cas_number="1120-71-4",
                    compound_id="0190f000-0000-7000-8000-0000000000c2",
                ),
                self.make_compound(
                    "1,3-丙烷磺酸内酯（工业级）",
                    cas_number="200-00-2",
                    compound_id="0190f000-0000-7000-8000-0000000000c3",
                ),
            ]
        )
        output = await SearchCompounds(repo).execute(TENANT, "1,3-丙烷磺酸内酯", None, 2)
        assert output.ok is True
        assert output.total == 3
        assert [item.name for item in output.items] == [
            "1,3-丙烷磺酸内酯",
            "1,3-丙烷磺酸内酯（工业级）",
        ]
        assert "3" in output.summary

    async def test_search_no_results_is_success_with_empty_list(self) -> None:
        repo = FakeRepository([self.make_compound()])
        output = await SearchCompounds(repo).execute(TENANT, "不存在的化合物", None, 10)
        assert output.ok is True
        assert output.items == []
        assert output.total == 0
        assert "未找到" in output.summary

    async def test_get_compound_returns_record_or_not_found(self) -> None:
        compound = self.make_compound()
        repo = FakeRepository([compound])
        output = await GetCompound(repo).execute(TENANT, str(compound.id))
        assert output.compound.name == "1,3-丙烷磺酸内酯"
        assert "1120-71-4" in output.summary
        with pytest.raises(LookupError):
            await GetCompound(repo).execute(TENANT, "0190f000-0000-7000-8000-00000000ffff")
        with pytest.raises(LookupError):
            await GetCompound(repo).execute(TENANT, "not-a-uuid")
        with pytest.raises(InvalidCompoundQuery):
            await GetCompound(repo).execute(TENANT, "  ")
