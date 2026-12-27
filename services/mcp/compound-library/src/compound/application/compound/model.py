from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sextans.contracts import (
    CompoundFilters,
    CompoundRecord,
    MCPErrorCode,
    SearchCompoundsInput,
)


class InvalidCompoundQuery(ValueError):
    """Raised when tool input violates the compound search contract."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
        self.code = MCPErrorCode.INVALID_INPUT


class CompoundNotFound(LookupError):
    def __init__(self, compound_id: str) -> None:
        super().__init__(compound_id)
        self.compound_id = compound_id


@dataclass(frozen=True)
class Compound:
    """A compound in the tenant's library; owns matching and filter rules."""

    id: UUID
    tenant_id: UUID
    name: str
    cas_number: str | None
    smiles: str | None
    molecular_formula: str | None
    molecular_weight: float | None
    properties: dict[str, Any] = field(default_factory=dict)
    source: str | None = None
    created_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Compound:
        return cls(
            id=row["id"],
            tenant_id=row["tenant_id"],
            name=row["name"],
            cas_number=row["cas_number"],
            smiles=row["smiles"],
            molecular_formula=row["molecular_formula"],
            molecular_weight=(
                float(row["molecular_weight"]) if row["molecular_weight"] is not None else None
            ),
            properties=dict(row["properties"] or {}),
            source=row["source"],
            created_at=row["created_at"],
        )

    def match_score(self, query: str) -> int:
        needle = query.strip().casefold()
        if not needle:
            return 0
        if str(self.id).casefold() == needle:
            return 100
        if self.cas_number and self.cas_number.casefold() == needle:
            return 90
        if self.smiles and self.smiles.casefold() == needle:
            return 80
        name = self.name.casefold()
        if name == needle:
            return 70
        if name.startswith(needle):
            return 60
        if needle in name:
            return 50
        if self.cas_number and needle in self.cas_number.casefold():
            return 40
        if self.molecular_formula and needle in self.molecular_formula.casefold():
            return 30
        if self.smiles and needle in self.smiles.casefold():
            return 20
        return 0

    def satisfies(self, filters: CompoundFilters | None) -> bool:
        if filters is None:
            return True
        if filters.molecular_weight_min is not None and (
            self.molecular_weight is None
            or self.molecular_weight < filters.molecular_weight_min
        ):
            return False
        if filters.molecular_weight_max is not None and (
            self.molecular_weight is None
            or self.molecular_weight > filters.molecular_weight_max
        ):
            return False
        if (
            filters.source is not None
            and (self.source or "").casefold() != filters.source.casefold()
        ):
            return False
        for key, bounds in filters.property_ranges.items():
            value = self.properties.get(key)
            if isinstance(value, bool) or not isinstance(value, int | float):
                return False
            if bounds.min is not None and value < bounds.min:
                return False
            if bounds.max is not None and value > bounds.max:
                return False
        return True

    def to_record(self) -> CompoundRecord:
        return CompoundRecord(
            compound_id=str(self.id),
            name=self.name,
            cas_number=self.cas_number,
            smiles=self.smiles,
            molecular_formula=self.molecular_formula,
            molecular_weight=self.molecular_weight,
            properties=self.properties,
            source=self.source,
        )


@dataclass(frozen=True)
class CompoundSearchCriteria:
    """Validated search request; rejects malformed input before touching storage."""

    query: str
    filters: CompoundFilters | None
    top_k: int

    def __post_init__(self) -> None:
        if not self.query.strip():
            raise InvalidCompoundQuery("检索关键词不能为空")
        self._validate_ranges(self.filters)

    @classmethod
    def from_request(cls, query: Any, filters: Any, top_k: Any) -> CompoundSearchCriteria:
        payload: dict[str, Any] = {"query": query, "top_k": top_k}
        if filters is not None:
            payload["filters"] = filters
        try:
            parsed = SearchCompoundsInput.model_validate(payload)
        except ValidationError as exc:
            raise InvalidCompoundQuery(cls._describe(exc)) from exc
        return cls(query=parsed.query.strip(), filters=parsed.filters, top_k=parsed.top_k)

    @staticmethod
    def _describe(exc: ValidationError) -> str:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first.get("loc", ())) or "参数"
        return f"查询参数不符合要求：{location} {first.get('msg', '')}".strip()

    @staticmethod
    def _validate_ranges(filters: CompoundFilters | None) -> None:
        if filters is None:
            return
        if (
            filters.molecular_weight_min is not None
            and filters.molecular_weight_max is not None
            and filters.molecular_weight_min > filters.molecular_weight_max
        ):
            raise InvalidCompoundQuery("分子量下限不能大于上限")
        for key, bounds in filters.property_ranges.items():
            if bounds.min is not None and bounds.max is not None and bounds.min > bounds.max:
                raise InvalidCompoundQuery(f"性质 {key} 的下限不能大于上限")
