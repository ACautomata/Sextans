from __future__ import annotations

from typing import Protocol
from uuid import UUID

from application.archive.model import (
    RawArchiveAnomaly,
    RawArchiveDraft,
    RawArchiveRecord,
    RawArchiveStatus,
)


class RawArchiveRepository(Protocol):
    def append(self, draft: RawArchiveDraft) -> RawArchiveRecord: ...
    def list_for_session(self, tenant_id: UUID, session_id: UUID) -> list[RawArchiveRecord]: ...
    def get(self, tenant_id: UUID, session_id: UUID, record_id: UUID) -> RawArchiveRecord: ...
    def status(self, tenant_id: UUID, session_id: UUID) -> RawArchiveStatus: ...
    def reconcile(self, tenant_id: UUID, session_id: UUID) -> list[RawArchiveAnomaly]: ...
