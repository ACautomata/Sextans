from __future__ import annotations

from typing import Protocol
from uuid import UUID

from memory.application.archive.model import (
    ActorRecordFilter,
    ArchiveRecordCandidate,
)


class CanonicalArchiveRepository(Protocol):
    async def search(
        self,
        scope: ActorRecordFilter,
        *,
        tenant_id: UUID,
        session_id: UUID,
        owner_id: UUID,
        query: str,
        row_limit: int,
    ) -> list[ArchiveRecordCandidate]: ...

    async def read(
        self, *, tenant_id: UUID, record_id: UUID
    ) -> ArchiveRecordCandidate | None: ...

    async def window(
        self,
        scope: ActorRecordFilter,
        *,
        tenant_id: UUID,
        session_id: UUID,
        owner_id: UUID,
        start_sequence: int,
        end_sequence: int | None,
        row_limit: int,
    ) -> list[ArchiveRecordCandidate]: ...
