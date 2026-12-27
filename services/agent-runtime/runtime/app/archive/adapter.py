from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from application.archive.model import RawArchiveDraft
from application.archive.use_case import AppendRawArchive

from runtime.app.archive.model import ArchiveAppendResult, ArchiveDraft


class DjangoArchiveRecorder:
    """Compatibility adapter for Django integration tests; production uses Postgres directly."""

    def __init__(self, repository) -> None:
        self._writer = AppendRawArchive(repository)

    async def append(self, draft: ArchiveDraft) -> ArchiveAppendResult:
        actor = draft.actor
        record = await self._writer.execute(
            RawArchiveDraft.create(
                tenant_id=UUID(actor.tenant_id),
                user_id=UUID(actor.user_id),
                session_id=UUID(actor.session_id),
                run_id=actor.run_id,
                actor_kind=actor.kind,
                role=actor.role,
                actor_id=actor.id,
                kind=draft.kind,
                payload=draft.payload,
                now=datetime.now(UTC),
                correlation_id=draft.correlation_id,
                causation_id=draft.causation_id,
                references=draft.references,
            )
        )
        return ArchiveAppendResult(record.id, record.sequence, record.sha256)
