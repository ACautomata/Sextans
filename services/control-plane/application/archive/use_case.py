from __future__ import annotations

import asyncio
from uuid import UUID

from application.archive.access import RawArchiveAccessPolicy, RuntimeActor
from application.archive.model import (
    RawArchiveAnomaly,
    RawArchiveDraft,
    RawArchiveRecord,
    RawArchiveStatus,
)
from application.archive.repository import RawArchiveRepository
from application.identity.model import User
from application.session.access import SessionAccessGuard


class ReadRawArchive:
    def __init__(self, sessions: SessionAccessGuard, archive: RawArchiveRepository) -> None:
        self._sessions = sessions
        self._archive = archive

    def list(self, user: User, session_id: UUID) -> list[RawArchiveRecord]:
        self._sessions.load(user, session_id)
        return self._archive.list_for_session(user.tenant_id, session_id)

    def get(self, user: User, session_id: UUID, record_id: UUID) -> RawArchiveRecord:
        self._sessions.load(user, session_id)
        return self._archive.get(user.tenant_id, session_id, record_id)

    def get_for_runtime_actor(
        self,
        user: User,
        session_id: UUID,
        record_id: UUID,
        actor: RuntimeActor,
    ) -> RawArchiveRecord:
        session = self._sessions.load(user, session_id)
        record = self._archive.get(user.tenant_id, session_id, record_id)
        RawArchiveAccessPolicy().authorize(actor, user, session, record)
        return record

    def status(self, user: User, session_id: UUID) -> RawArchiveStatus:
        self._sessions.load(user, session_id)
        return self._archive.status(user.tenant_id, session_id)

    def reconcile(self, user: User, session_id: UUID) -> list[RawArchiveAnomaly]:
        self._sessions.load(user, session_id)
        return self._archive.reconcile(user.tenant_id, session_id)


class AppendRawArchive:
    def __init__(self, repository: RawArchiveRepository) -> None:
        self._repository = repository

    async def execute(self, draft: RawArchiveDraft) -> RawArchiveRecord:
        return await asyncio.to_thread(self._repository.append, draft)
