from __future__ import annotations

from typing import Protocol
from uuid import UUID

from sextans_contracts.memory import DeclarativeMemoryEvent, HotNoteRevision

from memory.application.hot_note.model import ActorIdentity, TaskAccess


class HotNoteRepository(Protocol):
    async def current(self, tenant_id: UUID, session_id: UUID) -> HotNoteRevision | None: ...
    async def history(
        self, tenant_id: UUID, session_id: UUID, limit: int = 50
    ) -> list[HotNoteRevision]: ...
    async def append(
        self, revision: HotNoteRevision, event: DeclarativeMemoryEvent
    ) -> HotNoteRevision | None: ...
    async def ping(self) -> bool: ...


class TaskAccessRepository(Protocol):
    async def authorize(
        self, identity: ActorIdentity, session_id: UUID, *, write: bool
    ) -> TaskAccess | None: ...


class RepositoryHandle:
    """Mutable adapter lifetime holder; use cases still depend on the repository protocol."""

    def __init__(self, repository: HotNoteRepository | None = None) -> None:
        self._repository = repository

    @property
    def pool(self):
        if self._repository is None:
            return self
        return self.current_repository.pool

    @property
    def initialized(self) -> bool:
        return self._repository is not None

    @property
    def current_repository(self) -> HotNoteRepository:
        if self._repository is None:
            raise RuntimeError("memory repository is not initialized")
        return self._repository

    def set(self, repository: HotNoteRepository) -> None:
        self._repository = repository

    def clear(self) -> None:
        self._repository = None

    async def current(self, tenant_id: UUID, session_id: UUID) -> HotNoteRevision | None:
        return await self.current_repository.current(tenant_id, session_id)

    async def history(
        self, tenant_id: UUID, session_id: UUID, limit: int = 50
    ) -> list[HotNoteRevision]:
        return await self.current_repository.history(tenant_id, session_id, limit)

    async def append(
        self, revision: HotNoteRevision, event: DeclarativeMemoryEvent
    ) -> HotNoteRevision | None:
        return await self.current_repository.append(revision, event)

    async def ping(self) -> bool:
        return await self.current_repository.ping()
