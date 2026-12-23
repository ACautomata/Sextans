from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from formulation.application.formulation.model import Formulation, FormulationRule
from formulation.application.formulation.publication import Publication


class FormulationRepository(Protocol):
    async def list_active_rules(self, tenant_id: UUID) -> list[FormulationRule]: ...

    async def list_formulations(self, tenant_id: UUID) -> list[Formulation]: ...

    async def upsert_rules(
        self, tenant_id: UUID, rules: Sequence[FormulationRule]
    ) -> int: ...

    async def upsert_formulations(
        self, tenant_id: UUID, formulations: Sequence[Formulation]
    ) -> int: ...

    async def publish(self, tenant_id: UUID, publication: Publication) -> Publication: ...

    async def get_publication(self, tenant_id: UUID, operation_id: str) -> Publication | None: ...

    async def get_validation(self, tenant_id: UUID, validation_id: UUID) -> Publication | None: ...

    async def count_publications(self, tenant_id: UUID) -> int: ...

    async def ping(self) -> bool: ...


class RepositoryHandle:
    """Late-bound repository so the MCP server can be built before the DB pool opens."""

    def __init__(self, repository: FormulationRepository | None = None) -> None:
        self._repository = repository

    def set(self, repository: FormulationRepository) -> None:
        self._repository = repository

    def clear(self) -> None:
        self._repository = None

    @property
    def initialized(self) -> bool:
        return self._repository is not None

    @property
    def current(self) -> FormulationRepository:
        if self._repository is None:
            raise RuntimeError("formulation repository is not initialized")
        return self._repository

    async def list_active_rules(self, tenant_id: UUID) -> list[FormulationRule]:
        return await self.current.list_active_rules(tenant_id)

    async def list_formulations(self, tenant_id: UUID) -> list[Formulation]:
        return await self.current.list_formulations(tenant_id)

    async def upsert_rules(
        self, tenant_id: UUID, rules: Sequence[FormulationRule]
    ) -> int:
        return await self.current.upsert_rules(tenant_id, rules)

    async def upsert_formulations(
        self, tenant_id: UUID, formulations: Sequence[Formulation]
    ) -> int:
        return await self.current.upsert_formulations(tenant_id, formulations)

    async def publish(self, tenant_id: UUID, publication: Publication) -> Publication:
        return await self.current.publish(tenant_id, publication)

    async def get_publication(self, tenant_id: UUID, operation_id: str) -> Publication | None:
        return await self.current.get_publication(tenant_id, operation_id)

    async def get_validation(self, tenant_id: UUID, validation_id: UUID) -> Publication | None:
        return await self.current.get_validation(tenant_id, validation_id)

    async def count_publications(self, tenant_id: UUID) -> int:
        return await self.current.count_publications(tenant_id)

    async def ping(self) -> bool:
        return await self.current.ping()
