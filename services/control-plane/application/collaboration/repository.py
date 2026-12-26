from __future__ import annotations

from datetime import datetime
from typing import Protocol
from uuid import UUID

from sextans_contracts import CreateTeammateInput

from application.collaboration.model import CollaborationScope, Teammate


class TeammateRepository(Protocol):
    def create(
        self,
        scope: CollaborationScope,
        request: CreateTeammateInput,
        *,
        allowed_tools: tuple[str, ...] | None = None,
    ) -> Teammate: ...

    def get(self, scope: CollaborationScope, teammate_id: UUID) -> Teammate | None: ...

    def list(self, scope: CollaborationScope) -> list[Teammate]: ...


class CancelTeammateRepository(Protocol):
    def cancel(
        self, scope: CollaborationScope, teammate_id: UUID, now: datetime
    ) -> Teammate | None: ...


class TeamBoardAccess(Protocol):
    def get(self, scope: CollaborationScope, task_id: UUID): ...
