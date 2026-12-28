from __future__ import annotations

from typing import Protocol
from uuid import UUID

from runtime.app.hotnote.model import HotNoteSnapshot


class HotNoteReader(Protocol):
    """Reads the latest committed hot-note version for one tenant and research task."""

    async def current(
        self, tenant_id: UUID, session_id: UUID
    ) -> HotNoteSnapshot | None: ...
