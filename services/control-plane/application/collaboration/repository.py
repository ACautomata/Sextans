from __future__ import annotations

from datetime import datetime
from typing import Protocol
from uuid import UUID

from sextans.contracts import CreateTeammateInput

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


class GoalTeammateRepository(Protocol):
    def for_goal(self, goal_id: UUID) -> list[Teammate]: ...

    def retire_for_goal(self, goal_id: UUID, teammate: Teammate, now: datetime) -> None:
        """Persists the cancellation and its side effects for a terminal goal."""
        ...


class TeamBoardAccess(Protocol):
    def get(self, scope: CollaborationScope, task_id: UUID): ...
