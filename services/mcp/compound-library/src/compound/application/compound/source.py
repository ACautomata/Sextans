from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from sextans.common import Uuid7

from compound.application.compound.model import Compound


class InvalidCompoundRow(ValueError):
    pass


class InvalidCompoundSource(ValueError):
    pass


@dataclass(frozen=True)
class CompoundRow:
    """One imported row; invalid rows are skipped and counted, not fatal."""

    name: str
    cas_number: str | None = None
    smiles: str | None = None
    molecular_formula: str | None = None
    molecular_weight: float | None = None
    properties: dict[str, Any] = field(default_factory=dict)
    source: str | None = None
    compound_id: str | None = None
    parse_error: str | None = None

    def validate(self) -> CompoundRow:
        if self.parse_error:
            raise InvalidCompoundRow(self.parse_error)
        if not self.name.strip():
            raise InvalidCompoundRow("化合物名称不能为空")
        if self.molecular_weight is not None and self.molecular_weight <= 0:
            raise InvalidCompoundRow("分子量必须大于 0")
        if self.compound_id is not None:
            try:
                UUID(self.compound_id)
            except ValueError as exc:
                raise InvalidCompoundRow("化合物编号格式无效") from exc
        return self

    def to_compound(self, tenant_id: UUID, now: datetime) -> Compound:
        self.validate()
        return Compound(
            id=UUID(self.compound_id) if self.compound_id else Uuid7.new(),
            tenant_id=tenant_id,
            name=self.name.strip(),
            cas_number=self.cas_number.strip() if self.cas_number else None,
            smiles=self.smiles.strip() if self.smiles else None,
            molecular_formula=(
                self.molecular_formula.strip() if self.molecular_formula else None
            ),
            molecular_weight=self.molecular_weight,
            properties=self.properties,
            source=self.source.strip() if self.source else None,
            created_at=now,
        )


class CompoundSourceReader(Protocol):
    def read(self, source: str, format: str | None = None) -> list[CompoundRow]: ...
