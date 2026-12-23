from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sextans_contracts import ArtifactCard, ValidationReport


@dataclass(frozen=True)
class MoleculePublication:
    operation_id: str
    report: ValidationReport
    card: ArtifactCard | None


class PublicationConflict(ValueError):
    pass


class PublicationRepository(Protocol):
    async def publish(self, tenant_id: UUID, value: MoleculePublication) -> MoleculePublication: ...
    async def get_validation(
        self, tenant_id: UUID, validation_id: UUID
    ) -> MoleculePublication | None: ...


class InMemoryPublicationRepository:
    """Local process adapter for development only; production uses PostgreSQL."""

    def __init__(self) -> None:
        self._items: dict[tuple[UUID, str], MoleculePublication] = {}

    async def publish(self, tenant_id: UUID, value: MoleculePublication) -> MoleculePublication:
        key = (tenant_id, value.operation_id)
        existing = self._items.get(key)
        if existing:
            if existing.report.input_hash != value.report.input_hash:
                raise PublicationConflict("operation_id 已用于另一份输入")
            return existing
        self._items[key] = value
        return value

    async def get_validation(
        self, tenant_id: UUID, validation_id: UUID
    ) -> MoleculePublication | None:
        return next(
            (
                value
                for (tenant, _), value in self._items.items()
                if tenant == tenant_id and value.report.validation_id == str(validation_id)
            ),
            None,
        )
