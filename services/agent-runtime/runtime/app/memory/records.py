from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from runtime.app.memory.card import MemoryCard


@dataclass(frozen=True)
class ActorRecordFilter:
    """Actor visibility filter for canonical raw records and cards."""

    runtime_actors_only: bool
    actor_kind: str | None
    actor_id: str | None

    def matches(self, actor_kind: str, actor_id: str) -> bool:
        if self.runtime_actors_only:
            return actor_kind in ("main_assistant", "teammate") and bool(actor_id)
        return actor_kind == self.actor_kind and actor_id == self.actor_id


@dataclass(frozen=True)
class ArchiveRecord:
    record_id: UUID
    tenant_id: UUID
    user_id: UUID
    session_id: UUID
    sequence: int
    kind: str
    actor_kind: str
    actor_id: str
    role: str
    content: str
    sha256: str


@dataclass(frozen=True)
class ArchiveRecordReference:
    record_id: UUID
    tenant_id: UUID
    session_id: UUID
    user_id: UUID
    kind: str
    actor_kind: str
    actor_id: str
    complete: bool
    completed_at: datetime | None


@dataclass(frozen=True)
class RankedArchiveRecord:
    rank: float
    record: ArchiveRecord


@dataclass(frozen=True)
class RankedCard:
    rank: float
    card: MemoryCard
