from __future__ import annotations

from typing import Protocol
from uuid import UUID

from sextans.contracts.memory import MemoryIndexRevision


class MemoryIndexReadRepository(Protocol):
    def list(self, tenant_id: UUID, session_id: UUID) -> list[MemoryIndexRevision]: ...
