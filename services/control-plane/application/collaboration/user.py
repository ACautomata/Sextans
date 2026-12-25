from __future__ import annotations

from sextans_common import Uuid7

from application.collaboration.model import (
    CollaborationConflict,
    CollaborationForbidden,
    CollaborationScope,
)
from application.events.model import EventInput
from application.events.use_case import ReceiveEvent


class RequestTeamAdjustment:
    def __init__(self, events, board) -> None:
        self._events = events
        self._board = board

    def execute(self, scope: CollaborationScope, request) -> None:
        if scope.role not in {"admin", "member"}:
            raise CollaborationForbidden("a viewer cannot request team adjustments")
        if request.task_id is not None:
            task = self._board.get(scope, request.task_id)
            if task is None:
                raise CollaborationForbidden("adjustment task is outside the authorized scope")
            if (
                request.expected_task_version is not None
                and task.view.version != request.expected_task_version
            ):
                raise CollaborationConflict("task version conflict")
        ReceiveEvent(self._events).execute(
            EventInput(
                research_task_id=scope.research_task_id,
                actor_kind="user",
                actor_id=str(scope.user_id),
                type="user.message.received",
                correlation_id=request.idempotency_key,
                event_id=f"team-adjustment:{scope.research_task_id}:{request.idempotency_key}",
                payload={
                    "message_id": str(Uuid7.new()),
                    "message_seq": 0,
                    "content": [
                        {"type": "text", "text": f"用户请求主助手调整团队任务：{request.content}"}
                    ],
                    "team_adjustment": True,
                    "task_id": str(request.task_id) if request.task_id else None,
                },
            )
        )
