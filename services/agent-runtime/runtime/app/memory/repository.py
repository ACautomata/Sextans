from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from runtime.app.memory.authorization import MemoryGrant
from runtime.app.memory.card import MemoryCard, MemoryCardEvent
from runtime.app.memory.records import (
    ActorRecordFilter,
    ArchiveRecord,
    ArchiveRecordReference,
    RankedArchiveRecord,
    RankedCard,
)


@dataclass(frozen=True)
class SqlQueryResult:
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int
    bytes_returned: int
    truncated: bool


class MemoryCardTransaction(Protocol):
    async def find_by_idempotency_key(self, idempotency_key: str) -> MemoryCard | None: ...

    async def find_by_id(self, card_id: UUID) -> MemoryCard | None: ...

    async def latest_for_key(self, key: str) -> MemoryCard | None: ...

    async def active_cards(self) -> list[MemoryCard]: ...

    async def load_record_references(
        self, record_ids: Sequence[UUID]
    ) -> list[ArchiveRecordReference]: ...

    async def insert_card(self, card: MemoryCard, *, value_tsv: str) -> None: ...

    async def supersede(
        self, card_id: UUID, *, superseded_by: UUID, valid_to: datetime
    ) -> None: ...

    async def insert_event(self, event: MemoryCardEvent) -> None: ...


class MemoryCardRepository(Protocol):
    def transaction(
        self, *, tenant_id: UUID, session_id: UUID
    ) -> AbstractAsyncContextManager[MemoryCardTransaction]: ...

    async def pinned_cards(
        self, *, tenant_id: UUID, session_id: UUID
    ) -> list[MemoryCard]: ...

    async def active_cards(
        self, *, tenant_id: UUID, session_id: UUID
    ) -> list[MemoryCard]: ...

    async def search_cards(
        self,
        card_filter: ActorRecordFilter | None,
        *,
        tenant_id: UUID,
        session_id: UUID,
        query: str,
        row_limit: int,
    ) -> list[RankedCard]: ...


class MemoryArchiveRepository(Protocol):
    async def search(
        self,
        scope: ActorRecordFilter,
        *,
        tenant_id: UUID,
        session_id: UUID,
        owner_id: UUID,
        query: str,
        row_limit: int,
    ) -> list[RankedArchiveRecord]: ...

    async def read(
        self, *, tenant_id: UUID, record_id: UUID
    ) -> ArchiveRecord | None: ...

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
    ) -> list[ArchiveRecord]: ...


class MemorySqlRunner(Protocol):
    async def execute(
        self,
        grant: MemoryGrant,
        *,
        sql: str,
        row_limit: int,
        byte_limit: int,
        timeout_ms: int,
    ) -> SqlQueryResult: ...
