from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sextans_contracts.memory import (
    HotNoteContent,
    HotNoteHistoryOutput,
    HotNoteReadOutput,
    HotNoteUpdateOutput,
)

from memory.application.hot_note.model import (
    ActorIdentity,
    HotNoteAggregate,
    HotNoteConflict,
    HotNoteNotFound,
)
from memory.application.hot_note.repository import HotNoteRepository, TaskAccessRepository


class HotNoteUseCase:
    def __init__(self, repository: HotNoteRepository, access: TaskAccessRepository) -> None:
        self._repository = repository
        self._access = access

    async def _authorized(self, identity: ActorIdentity, session_id: UUID, write: bool):
        task = await self._access.authorize(identity, session_id, write=write)
        if task is None:
            raise HotNoteNotFound(str(session_id))
        task.authorize(identity, write=write)
        return task

    async def read(self, identity: ActorIdentity, session_id: UUID) -> HotNoteReadOutput:
        await self._authorized(identity, session_id, False)
        note = await self._repository.current(identity.tenant_id, session_id)
        return HotNoteReadOutput(
            session_id=session_id, version=note.version if note else 0, note=note
        )

    async def history(
        self, identity: ActorIdentity, session_id: UUID, limit: int = 50
    ) -> HotNoteHistoryOutput:
        await self._authorized(identity, session_id, False)
        versions = await self._repository.history(identity.tenant_id, session_id, limit)
        return HotNoteHistoryOutput(session_id=session_id, versions=versions)

    async def update(
        self,
        identity: ActorIdentity,
        session_id: UUID,
        expected_version: int,
        content: HotNoteContent,
    ) -> HotNoteUpdateOutput:
        await self._authorized(identity, session_id, True)
        current = await self._repository.current(identity.tenant_id, session_id)
        actual_version = current.version if current else 0
        if expected_version != actual_version:
            raise HotNoteConflict(expected_version, actual_version)
        revision, event = HotNoteAggregate(current).revise(
            tenant_id=identity.tenant_id,
            session_id=session_id,
            author_id=identity.user_id,
            expected_version=expected_version,
            content=content,
            now=datetime.now(UTC),
        )
        stored = await self._repository.append(revision, event)
        if stored is None:
            latest = await self._repository.current(identity.tenant_id, session_id)
            raise HotNoteConflict(expected_version, latest.version if latest else 0)
        return HotNoteUpdateOutput(
            session_id=session_id,
            version=stored.version,
            note=stored,
            events=[event],
        )
