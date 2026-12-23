from __future__ import annotations

from typing import Protocol
from uuid import UUID

from sextans_contracts.memory import DeclarativeMemoryEvent, MemoryIndexRevision

from memory.application.index.model import RawRecordReference


class MemoryIndexRepository(Protocol):
    async def get(
        self, tenant_id: UUID, session_id: UUID, index_id: UUID
    ) -> MemoryIndexRevision | None: ...
    async def by_idempotency_key(
        self, tenant_id: UUID, session_id: UUID, key: str
    ) -> MemoryIndexRevision | None: ...
    async def append(
        self, revision: MemoryIndexRevision, event: DeclarativeMemoryEvent
    ) -> MemoryIndexRevision | None: ...


class RawReferenceRepository(Protocol):
    async def load(self, record_id: UUID) -> RawRecordReference | None: ...
