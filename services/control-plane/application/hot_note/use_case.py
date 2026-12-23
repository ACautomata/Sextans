from __future__ import annotations

from uuid import UUID

from sextans_contracts.memory import HotNoteHistoryOutput, HotNoteReadOutput

from application.hot_note.repository import HotNoteReadRepository
from application.identity.model import User
from application.session.access import SessionAccessGuard


class ReadHotNote:
    """Read-only projection guarded by the same real-user research-task policy."""

    def __init__(self, sessions: SessionAccessGuard, notes: HotNoteReadRepository) -> None:
        self._sessions = sessions
        self._notes = notes

    def current(self, user: User, session_id: UUID) -> HotNoteReadOutput:
        self._sessions.load(user, session_id)
        note = self._notes.current(user.tenant_id, session_id)
        return HotNoteReadOutput(
            session_id=session_id, version=note.version if note else 0, note=note
        )

    def history(self, user: User, session_id: UUID, limit: int = 50) -> HotNoteHistoryOutput:
        self._sessions.load(user, session_id)
        return HotNoteHistoryOutput(
            session_id=session_id,
            versions=self._notes.history(user.tenant_id, session_id, limit),
        )
