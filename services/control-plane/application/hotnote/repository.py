from __future__ import annotations

from typing import Protocol
from uuid import UUID

from sextans_contracts.memory import HotNoteRevision


class HotNoteReadRepository(Protocol):
    def current(self, tenant_id: UUID, session_id: UUID) -> HotNoteRevision | None: ...
    def history(
        self, tenant_id: UUID, session_id: UUID, limit: int = 50
    ) -> list[HotNoteRevision]: ...
