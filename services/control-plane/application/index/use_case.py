from __future__ import annotations

from uuid import UUID

from sextans.contracts.memory import MemoryIndexListOutput

from application.identity.model import User
from application.index.repository import MemoryIndexReadRepository
from application.session.access import SessionAccessGuard


class ListMemoryIndexes:
    def __init__(self, sessions: SessionAccessGuard, indexes: MemoryIndexReadRepository) -> None:
        self._sessions = sessions
        self._indexes = indexes

    def execute(self, user: User, session_id: UUID) -> MemoryIndexListOutput:
        self._sessions.load(user, session_id)
        return MemoryIndexListOutput(indexes=self._indexes.list(user.tenant_id, session_id))
