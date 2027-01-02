from __future__ import annotations

from typing import Protocol
from uuid import UUID

from sextans.contracts import MemoryCardListOutput


class MemoryCardGateway(Protocol):
    def list_cards(
        self, *, tenant_id: UUID, user_id: UUID, session_id: UUID, request_id: str
    ) -> MemoryCardListOutput: ...
