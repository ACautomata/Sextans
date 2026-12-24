from __future__ import annotations

from uuid import UUID

from sextans_contracts import CreateTeamTaskInput, SendTeamMessageInput, UpdateTeamTaskInput

from application.collaboration.model import (
    CollaborationActor,
    CollaborationForbidden,
    CollaborationScope,
)


class CreateBoardTask:
    def __init__(self, board) -> None:
        self._board = board

    def execute(
        self, scope: CollaborationScope, actor: CollaborationActor, request: CreateTeamTaskInput
    ):
        if not actor.main and request.parent_task_id is None:
            raise CollaborationForbidden("teammates may only create subtasks")
        if actor.kind not in {"main_assistant", "teammate"}:
            raise CollaborationForbidden("only agents can create team tasks")
        return self._board.create(scope, actor, request)


class UpdateBoardTask:
    def __init__(self, board) -> None:
        self._board = board

    def execute(self, scope, actor, task_id: UUID, request: UpdateTeamTaskInput):
        if actor.kind not in {"main_assistant", "teammate"}:
            raise CollaborationForbidden("only agents can update team tasks")
        task = self._board.update(scope, actor, task_id, request)
        if task is None:
            raise CollaborationForbidden("task is outside the authorized research task")
        return task


class ReadTeamBoard:
    def __init__(self, board) -> None:
        self._board = board

    def execute(self, scope: CollaborationScope):
        return self._board.list(scope)

    def task(self, scope: CollaborationScope, task_id: UUID):
        return self._board.get(scope, task_id)


class SendBoardMessage:
    def __init__(self, messages) -> None:
        self._messages = messages

    def execute(self, scope, actor, request: SendTeamMessageInput):
        return self._messages.send(scope, actor, request)
