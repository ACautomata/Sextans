from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from application.collaboration.use_case import RetireGoalTeammates
from application.events.model import EventInput
from application.events.use_case import ReceiveEvent
from django.db import transaction
from sextans.common import Uuid7
from sextans.contracts import TeammateBudget, TeammateCancelRequest, TeammateRunRequest

from adapter.db.collaboration_repository import DjangoTeammateRepository
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import (
    Goal,
    ReviewConfirmation,
    Session,
    TaskEventOutbox,
    Teammate,
    TeamMessage,
)
from adapter.db.teammate_mailbox import TeammateMailbox


class TeammateRunRequests:
    """Builds runtime run requests from persisted teammate and outbox rows."""

    def from_row(self, row: Teammate, outbox: TaskEventOutbox) -> TeammateRunRequest:
        return TeammateRunRequest(
            goal=Goal.current_data(row.tenant_id, row.task_id) if row.goal_id else None,
            research_task_id=row.task_id,
            teammate_id=row.id,
            actor_id=row.actor_id,
            tenant_id=row.tenant_id,
            user_id=row.user_id,
            role=row.role,
            name=row.name,
            task=row.assignment,
            tools=row.tools,
            context_refs=row.context_refs,
            budget=TeammateBudget.model_validate(row.budget),
            run_id=outbox.payload["run_id"],
            request_id=outbox.payload["request_id"],
            tool_call_id=row.tool_call_id,
        )


class DjangoTeammateDispatcher:
    def request_for(self, outbox: TaskEventOutbox) -> TeammateRunRequest | None:
        with transaction.atomic(using="session"):
            Session.objects.using("session").select_for_update().get(id=outbox.task_id)
            row = (
                Teammate.objects.using("session")
                .select_for_update()
                .filter(id=outbox.payload.get("teammate_id"))
                .first()
            )
            if row is None:
                return None
            if row.goal_id:
                goal = Goal.objects.get(pk=row.goal_id)
                if goal.status in {"paused", "blocked"}:
                    return None
                if goal.status in {"completed", "cancelled"}:
                    now = datetime.now(UTC)
                    RetireGoalTeammates(DjangoTeammateRepository()).execute(goal.id, now)
                    outbox.published_at = now
                    outbox.save(using="session", update_fields=["published_at"])
                    return None
            if row.status in {"failed", "cancelled"}:
                outbox.published_at = datetime.now(UTC)
                outbox.save(using="session", update_fields=["published_at"])
                return None
            if row.status == "waiting" and (
                ReviewConfirmation.objects.using("session")
                .filter(
                    session_id=row.task_id,
                    actor_id=row.actor_id,
                    run_id=row.run_id,
                    status="pending",
                )
                .exists()
            ):
                return None
            request = TeammateMailbox.bind(
                row, outbox, TeammateRunRequests().from_row(row, outbox)
            )
            if request is None:
                return None
            if row.status in {"created", "waiting", "completed"}:
                row.status = "executing"
                row.run_id = request.run_id
                row.deadline_at = datetime.now(UTC) + timedelta(
                    seconds=request.budget.timeout_seconds
                )
                row.updated_at = datetime.now(UTC)
                row.save(
                    using="session",
                    update_fields=["status", "run_id", "deadline_at", "updated_at"],
                )
            return request

    def pending(self, limit: int = 20) -> list[TaskEventOutbox]:
        return list(
            TaskEventOutbox.objects.using("session")
            .filter(
                event_type__in=["teammate.run.requested", "teammate.cancel.requested"],
                published_at__isnull=True,
            )
            .order_by("created_at")[:limit]
        )

    def cancellation_for(self, outbox: TaskEventOutbox) -> TeammateCancelRequest | None:
        with transaction.atomic(using="session"):
            row = (
                Teammate.objects.using("session")
                .select_for_update()
                .filter(id=outbox.payload.get("teammate_id"))
                .first()
            )
            if row is None or row.run_id is None or (
                outbox.payload.get("run_id") and row.run_id != outbox.payload["run_id"]
            ):
                outbox.published_at = datetime.now(UTC)
                outbox.save(using="session", update_fields=["published_at"])
                return None
            return TeammateCancelRequest(
                research_task_id=row.task_id,
                teammate_id=row.id,
                actor_id=row.actor_id,
                tenant_id=row.tenant_id,
                user_id=row.user_id,
                run_id=row.run_id,
                request_id=outbox.idempotency_key,
            )

    def expire(self, now: datetime | None = None) -> int:
        return TeammateDeadlineEnforcer().expire(now)

    def published(self, outbox_id) -> None:
        outbox = TaskEventOutbox.objects.using("session").filter(id=outbox_id).first()
        if outbox is None:
            return
        message_id = outbox.payload.get("message_id")
        if message_id is not None:
            remaining = (
                TaskEventOutbox.objects.using("session")
                .filter(
                    event_type="teammate.run.requested",
                    payload__message_id=message_id,
                )
                .exclude(id=outbox_id)
                .count()
            )
            if remaining:
                with transaction.atomic(using="session"):
                    message = TeamMessage.objects.using("session").filter(id=message_id).first()
                    if message is not None:
                        TaskEventOutbox.objects.using("session").get_or_create(
                            idempotency_key=f"teammate-message-retry:{message_id}",
                            defaults={
                                **{
                                    key: getattr(outbox, key)
                                    for key in ["tenant_id", "task_id", "event_type", "payload"]
                                },
                                "id": uuid4(),
                                "created_at": datetime.now(UTC),
                            },
                        )
        outbox.published_at = datetime.now(UTC)
        outbox.save(using="session", update_fields=["published_at"])


class TeammateDeadlineEnforcer:
    def expire(self, now: datetime | None = None) -> int:

        current = now or datetime.now(UTC)
        rows = list(
            Teammate.objects.using("session").filter(
                status__in=["created", "executing", "waiting"], deadline_at__lt=current
            )
        )
        for row in rows:
            with transaction.atomic(using="session"):
                locked = (
                    Teammate.objects.using("session")
                    .select_for_update()
                    .filter(
                        id=row.id,
                        status__in=["created", "executing", "waiting"],
                        deadline_at__lt=current,
                    )
                    .first()
                )
                if locked is None:
                    continue
                locked.status = "failed"
                locked.error = {"code": "TIMEOUT", "message": "协作者超过本次任务的时间预算"}
                locked.updated_at = current
                locked.save(using="session", update_fields=["status", "error", "updated_at"])
                if locked.run_id is not None:
                    TaskEventOutbox.objects.using("session").get_or_create(
                        idempotency_key=f"teammate-cancel:{locked.id}",
                        defaults={
                            "id": Uuid7.new(),
                            "tenant_id": locked.tenant_id,
                            "task_id": locked.task_id,
                            "event_type": "teammate.cancel.requested",
                            "payload": {
                                "teammate_id": str(locked.id),
                                "run_id": locked.run_id,
                            },
                            "created_at": current,
                        },
                    )
                ReceiveEvent(DjangoEventRepository()).execute(
                    EventInput(
                        research_task_id=locked.task_id,
                        actor_kind="teammate",
                        actor_id=locked.actor_id,
                        type="teammate.failed",
                        correlation_id=locked.run_id or str(locked.id),
                        event_id=f"teammate-terminal:{locked.id}",
                        payload={
                            "operation_id": str(locked.id),
                            "tool_call_id": locked.tool_call_id,
                            "tool_name": "create_teammate",
                            "run_id": locked.run_id,
                            "output": None,
                            "error": locked.error,
                            "teammate_id": str(locked.id),
                        },
                    )
                )
        return len(rows)
