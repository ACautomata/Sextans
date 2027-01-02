from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from sextans.contracts import ActorKind, CreateTeammateInput

from application.collaboration.model import (
    CollaborationForbidden,
    CollaborationScope,
    Teammate,
)
from application.collaboration.repository import (
    CancelTeammateRepository,
    GoalTeammateRepository,
    TeammateRepository,
)


class TerminalGoal(Protocol):
    id: UUID
    status: str


class CreateTeammate:
    def __init__(self, teammates: TeammateRepository) -> None:
        self._teammates = teammates

    def execute(
        self,
        scope: CollaborationScope,
        request: CreateTeammateInput,
        *,
        actor_kind: str,
        allowed_tools: tuple[str, ...] | None = None,
    ) -> Teammate:
        if not ActorKind.is_main_assistant(actor_kind) or scope.role not in {"admin", "member"}:
            raise CollaborationForbidden("only the main assistant with write access may create")
        if len(request.context_refs) > request.budget.max_context_refs:
            raise CollaborationForbidden("context reference budget exceeded")
        return self._teammates.create(scope, request, allowed_tools=allowed_tools)


class ListTeammates:
    def __init__(self, teammates: TeammateRepository) -> None:
        self._teammates = teammates

    def execute(self, scope: CollaborationScope) -> list[Teammate]:
        return self._teammates.list(scope)


class GetTeammate:
    def __init__(self, teammates: TeammateRepository) -> None:
        self._teammates = teammates

    def execute(self, scope: CollaborationScope, teammate_id: UUID) -> Teammate | None:
        return self._teammates.get(scope, teammate_id)


class CancelTeammate:
    def __init__(self, teammates: CancelTeammateRepository) -> None:
        self._teammates = teammates

    def execute(self, scope: CollaborationScope, teammate_id: UUID) -> Teammate | None:
        if scope.role not in {"admin", "member"}:
            raise CollaborationForbidden("a viewer cannot cancel teammates")
        return self._teammates.cancel(scope, teammate_id, datetime.now(UTC))


class RetireGoalTeammates:
    """Single entry for a goal reaching a terminal state: every teammate it owns ends."""

    TERMINAL = frozenset({"completed", "cancelled"})

    def __init__(self, teammates: GoalTeammateRepository) -> None:
        self._teammates = teammates

    def execute(self, goal: TerminalGoal, now: datetime) -> None:
        if goal.status not in self.TERMINAL:
            return
        for teammate in self._teammates.for_goal(goal.id):
            if teammate.terminal:
                continue
            ended = teammate.cancel(now, retired_by_goal=True)
            self._teammates.retire_for_goal(goal.id, ended, now)
