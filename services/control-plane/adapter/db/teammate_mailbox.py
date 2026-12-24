from __future__ import annotations

from sextans_contracts import TeammateRunRequest, TeamMessageView

from adapter.db.session.models import Teammate, TeamMessage, TeamTask


class TeammateMailbox:
    """Binds queued work to the existing serial teammate run; transport stays in the outbox."""

    @staticmethod
    def bind(row: Teammate, outbox, request: TeammateRunRequest) -> TeammateRunRequest | None:
        if row.status == "executing":
            return None
        task = None
        dispatch_task_id = outbox.payload.get("team_task_id")
        messages = []
        if outbox.payload.get("message_id") is not None:
            messages = list(
                TeamMessage.objects.using("session").filter(
                    id=outbox.payload["message_id"],
                    research_task_id=row.task_id,
                    recipient_actor_id=row.actor_id,
                )
            )
        task_id = dispatch_task_id or (messages[0].task_id if messages else None)
        if task_id is None and row.status == "created":
            task = (
                TeamTask.objects.using("session")
                .select_for_update()
                .filter(
                    research_task_id=row.task_id,
                    assignee_actor_id=row.actor_id,
                    status="ready",
                )
                .order_by("created_at")
                .first()
            )
            if task is not None:
                from adapter.db.board_repository import DjangoTeamBoardRepository

                DjangoTeamBoardRepository().dispatching(task, request.request_id)
                dispatch_task_id = str(task.id)
                task_id = dispatch_task_id
        if task_id is not None:
            task = (
                TeamTask.objects.using("session")
                .select_for_update()
                .filter(
                    id=task_id,
                    research_task_id=row.task_id,
                    tenant_id=row.tenant_id,
                    **(
                        {"assignee_actor_id": row.actor_id}
                        if dispatch_task_id is not None
                        else {}
                    ),
                )
                .exclude(status__in=["failed", "cancelled"])
                .first()
            )
            if task is None:
                return None
        if task is not None and dispatch_task_id is not None and task.status == "ready":
            from adapter.db.board_repository import DjangoTeamBoardRepository

            DjangoTeamBoardRepository().dispatching(task, request.request_id)
        assignment = request.task if task is None else f"{task.title}\n\n{task.detail}"
        return request.model_copy(
            update={
                "task": assignment,
                "team_task_id": task.id if dispatch_task_id is not None and task else None,
                "mailbox_messages": [
                    TeamMessageView(
                        id=message.id,
                        research_task_id=message.research_task_id,
                        task_id=message.task_id,
                        sender_actor_id=message.sender_actor_id,
                        recipient_actor_id=message.recipient_actor_id,
                        content=message.content,
                        causal_id=message.causal_id,
                        correlation_id=message.correlation_id,
                        record_refs=message.record_refs,
                        created_at=message.created_at.isoformat(),
                    )
                    for message in messages
                ],
            }
        )

