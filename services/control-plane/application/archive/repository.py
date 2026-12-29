from __future__ import annotations

from typing import Protocol
from uuid import UUID

from application.archive.model import (
    RawArchiveAnomaly,
    RawArchiveDraft,
    RawArchiveRecord,
    RawArchiveSearchCandidate,
    RawArchiveSearchEntry,
    RawArchiveStatus,
)


class RawArchiveRepository(Protocol):
    def append(self, draft: RawArchiveDraft) -> RawArchiveRecord: ...
    def list_for_session(self, tenant_id: UUID, session_id: UUID) -> list[RawArchiveRecord]: ...
    def get(self, tenant_id: UUID, session_id: UUID, record_id: UUID) -> RawArchiveRecord: ...
    def status(self, tenant_id: UUID, session_id: UUID) -> RawArchiveStatus: ...
    def reconcile(self, tenant_id: UUID, session_id: UUID) -> list[RawArchiveAnomaly]: ...


class RawArchiveSearchRepository(Protocol):
    def missing_candidates(
        self, limit: int, after: tuple[UUID, int] | None = None
    ) -> list[RawArchiveSearchCandidate]: ...
    def insert_entry(self, entry: RawArchiveSearchEntry) -> bool: ...
    def index_draft(
        self, draft: RawArchiveDraft, record_id: UUID, sequence: int, object_key: str
    ) -> bool: ...
