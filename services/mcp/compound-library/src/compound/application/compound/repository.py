from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from compound.application.compound.model import Compound, CompoundSearchCriteria


class CompoundRepository(Protocol):
    async def search(
        self, tenant_id: UUID, criteria: CompoundSearchCriteria
    ) -> list[Compound]: ...

    async def get(self, tenant_id: UUID, compound_id: UUID) -> Compound | None: ...

    async def upsert_many(self, tenant_id: UUID, compounds: Sequence[Compound]) -> int: ...

    async def ping(self) -> bool: ...


class RepositoryHandle:
    """Late-bound repository so the MCP server can be built before the DB pool opens."""

    def __init__(self, repository: CompoundRepository | None = None) -> None:
        self._repository = repository

    def set(self, repository: CompoundRepository) -> None:
        self._repository = repository

    def clear(self) -> None:
        self._repository = None

    @property
    def initialized(self) -> bool:
        return self._repository is not None

    @property
    def current(self) -> CompoundRepository:
        if self._repository is None:
            raise RuntimeError("compound repository is not initialized")
        return self._repository

    async def search(self, tenant_id: UUID, criteria: CompoundSearchCriteria) -> list[Compound]:
        return await self.current.search(tenant_id, criteria)

    async def get(self, tenant_id: UUID, compound_id: UUID) -> Compound | None:
        return await self.current.get(tenant_id, compound_id)

    async def upsert_many(self, tenant_id: UUID, compounds: Sequence[Compound]) -> int:
        return await self.current.upsert_many(tenant_id, compounds)

    async def ping(self) -> bool:
        return await self.current.ping()
