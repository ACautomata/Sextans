from __future__ import annotations

from uuid import UUID

from sextans.common import Uuid7
from sextans.contracts import MemoryCardListOutput

from application.identity.model import User
from application.memory.repository import MemoryCardGateway
from application.session.access import SessionAccessGuard


class ListMemoryCards:
    """Reads the session memory cards from the agent runtime for the context panel."""

    def __init__(self, sessions: SessionAccessGuard, cards: MemoryCardGateway) -> None:
        self._sessions = sessions
        self._cards = cards

    def execute(self, user: User, session_id: UUID) -> MemoryCardListOutput:
        session = self._sessions.load(user, session_id)
        # The runtime scopes memory cards by session owner; this guard has already
        # authorized the requesting user (owner, admin or viewer) for the session.
        return self._cards.list_cards(
            tenant_id=session.tenant_id,
            user_id=session.user_id,
            session_id=session.id,
            request_id=str(Uuid7.new()),
        )
