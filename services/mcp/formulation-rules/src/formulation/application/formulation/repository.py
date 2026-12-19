from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from formulation.application.formulation.model import Formulation, FormulationRule


class FormulationRepository(Protocol):
    async def list_active_rules(self, tenant_id: UUID) -> list[FormulationRule]: ...

    async def list_formulations(self, tenant_id: UUID) -> list[Formulation]: ...

    async def upsert_rules(
        self, tenant_id: UUID, rules: Sequence[FormulationRule]
    ) -> int: ...

    async def upsert_formulations(
        self, tenant_id: UUID, formulations: Sequence[Formulation]
    ) -> int: ...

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

    async def ping(self) -> bool:
        return await self.current.ping()
