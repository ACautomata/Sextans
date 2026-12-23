from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from runtime_app.archive.model import (
    ArchiveAppendResult,
    ArchiveDraft,
    ArchiveRecord,
)


class InMemoryArchiveRecorder:
    """Executable archive adapter for runtime seams and fault injection."""

    def __init__(self) -> None:
        self._records: dict[UUID, list[ArchiveRecord]] = {}

    async def append(self, draft: ArchiveDraft) -> ArchiveAppendResult:
        records = self._records.setdefault(UUID(draft.actor.session_id), [])
        existing = next((record for record in records if record.id == draft.id), None)
        if existing is not None:
            if existing.sha256 != draft.sha256:
                raise ValueError("archive identity cannot change content")
            return ArchiveAppendResult(existing.id, existing.sequence, existing.sha256)
        record = ArchiveRecord(
            id=draft.id,
            sequence=len(records) + 1,
            actor=draft.actor,
            kind=draft.kind,
            payload=draft.payload,
            payload_text=draft.payload_text,
            sha256=draft.sha256,
            integrity="complete",
            source="raw_runtime",
            created_at=datetime.now(UTC),
            references=draft.references,
        )
        records.append(record)
        return ArchiveAppendResult(record.id, record.sequence, record.sha256)

    async def list_records(self, session_id: UUID) -> list[ArchiveRecord]:
        return list(self._records.get(session_id, []))
