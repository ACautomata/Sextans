from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from application.collaboration.message import CollaborationMessage
from application.collaboration.model import CollaborationConflict, CollaborationForbidden
from application.events.model import EventInput
from application.events.use_case import ReceiveEvent
from django.db import transaction
from sextans_common import Uuid7
from sextans_contracts import ActorKind, SendTeamMessageInput, TeamMessageView

from adapter.db.archive.models import RawArchiveRecord
from adapter.db.collaboration_archive import CollaborationArchive
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import (
    Session,
    TaskEventOutbox,
    Teammate,
    TeamMessage,
    TeamTask,
)
from adapter.events.team_stream import TeamStreamPublisher


class DjangoTeamMessageRepository:
    def __init__(self, archive: CollaborationArchive | None = None) -> None:
        self._archive = archive or CollaborationArchive()

    @staticmethod
    def _view(row: TeamMessage) -> TeamMessageView:
        return TeamMessageView(
            id=row.id,
            research_task_id=row.research_task_id,
            task_id=row.task_id,
            sender_actor_id=row.sender_actor_id,
            recipient_actor_id=row.recipient_actor_id,
            content=row.content,
            causal_id=row.causal_id,
            correlation_id=row.correlation_id,
            record_refs=row.record_refs,
            created_at=row.created_at.isoformat(),
        )

    def send(self, scope, actor, request: SendTeamMessageInput):
        research_task = Session.objects.using("session").get(id=scope.research_task_id)
        if research_task.tenant_id != scope.tenant_id or research_task.user_id != scope.user_id:
            raise CollaborationForbidden("research task scope mismatch")
        existing = (
            TeamMessage.objects.using("session")
            .filter(
                research_task_id=research_task.id,
                sender_actor_id=actor.id,
                idempotency_key=request.idempotency_key,
            )
            .first()
        )
        if existing is not None:
            return self._view(existing)
        self._validate(scope, actor, research_task, request)
        message = CollaborationMessage.create(scope, actor.id, request)
        refs = self._record_refs(scope, request.record_refs)
        payload = {
            "message_id": message.id,
            "task_id": str(request.task_id),
            "sender_actor_id": message.sender_actor_id,
            "recipient_actor_id": message.recipient_actor_id,
            "content": message.content,
            "causal_id": message.causal_id,
            "correlation_id": message.correlation_id,
            "record_refs": request.record_refs,
            "record_ref_ids": refs,
        }
        raw_ref = self._archive.append(scope, actor, "collaboration.message", message.id, payload)
        with transaction.atomic(using="session"):
            research_task = (
                Session.objects.using("session").select_for_update().get(id=scope.research_task_id)
            )
            existing = (
                TeamMessage.objects.using("session")
                .filter(
                    research_task_id=research_task.id,
                    sender_actor_id=actor.id,
                    idempotency_key=request.idempotency_key,
                )
                .first()
            )
            if existing is not None:
                return self._view(existing)
            self._validate(scope, actor, research_task, request)
            row = TeamMessage.objects.using("session").create(
                id=message.id,
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
                research_task_id=research_task.id,
                task_id=request.task_id,
                sender_actor_id=message.sender_actor_id,
                recipient_actor_id=message.recipient_actor_id,
                content=message.content,
                causal_id=message.causal_id,
                correlation_id=message.correlation_id,
                record_refs=[raw_ref, *request.record_refs],
                idempotency_key=request.idempotency_key,
                created_at=datetime.now(UTC),
            )
            self._deliver(row)
            return self._view(row)

    @staticmethod
    def _record_refs(scope, references: list[str]) -> tuple[UUID, ...]:
        records = []
        for reference in references:
            try:
                record_id = UUID(reference.removeprefix("raw:"))
            except ValueError as exc:
                raise CollaborationForbidden("invalid raw record reference") from exc
            record = (
                RawArchiveRecord.objects.using("session")
                .filter(
                    id=record_id,
                    tenant_id=scope.tenant_id,
                    session_id=scope.research_task_id,
                    complete=True,
                )
                .first()
            )
            if record is None:
                raise CollaborationForbidden(
                    "record reference is outside the authorized research task"
                )
            records.append(record_id)
        return tuple(records)

    @staticmethod
    def _validate(scope, actor, research_task, request) -> None:
        task = (
            TeamTask.objects.using("session")
            .filter(
                id=request.task_id,
                research_task_id=research_task.id,
                tenant_id=scope.tenant_id,
            )
            .first()
        )
        if task is None:
            raise CollaborationForbidden("message task is outside the authorized research task")
        if (
            request.recipient_actor_id != "main"
            and not Teammate.objects.using("session")
            .filter(
                task_id=research_task.id,
                actor_id=request.recipient_actor_id,
            )
            .exclude(status="cancelled")
            .exists()
        ):
            raise CollaborationForbidden("recipient is outside this agent team")
        if actor.is_teammate and task.assignee_actor_id != actor.id:
            raise CollaborationForbidden("a teammate may only discuss its assigned tasks")
        cutoff = datetime.now(UTC) - timedelta(minutes=1)
        count = (
            TeamMessage.objects.using("session")
            .filter(
                research_task_id=research_task.id,
                sender_actor_id=actor.id,
                created_at__gte=cutoff,
            )
            .count()
        )
        if count >= 30:
            raise CollaborationConflict("message rate limit is 30 per minute")

    @staticmethod
    def _deliver(row: TeamMessage) -> None:
        view = DjangoTeamMessageRepository._view(row)
        payload = {
            "message_id": str(row.id),
            "message": view.model_dump(mode="json"),
            "operation_id": str(row.id),
            "tool_call_id": str(row.id),
            "tool_name": "receive_team_message",
            "output": {"message": view.model_dump(mode="json")},
        }
        events = DjangoEventRepository()
        source = EventInput(
            research_task_id=row.research_task_id,
            actor_kind=(
                ActorKind.TEAMMATE
                if ActorKind.teammate_id_from_actor_id(row.sender_actor_id) is not None
                else ActorKind.MAIN_ASSISTANT
            ),
            actor_id=row.sender_actor_id,
            type="collaboration.message.received",
            causal_id=row.causal_id,
            correlation_id=row.correlation_id,
            event_id=f"team-message:{row.id}",
            payload=payload,
        )
        if row.recipient_actor_id == "main":
            received = ReceiveEvent(events).execute(source)
        else:
            # A message addressed to a teammate is delivered by that actor's own
            # Outbox; recording it as a processed notification preserves the task
            # event without waking the main assistant for its own outgoing message.
            received = events.receive_notification(source)
        TeamStreamPublisher.on_commit(received.event)
        if row.recipient_actor_id != "main":
            teammate = Teammate.objects.using("session").get(
                task_id=row.research_task_id, actor_id=row.recipient_actor_id
            )
            TaskEventOutbox.objects.using("session").get_or_create(
                idempotency_key=f"teammate-message:{row.id}",
                defaults={
                    "id": Uuid7.new(),
                    "tenant_id": row.tenant_id,
                    "task_id": row.research_task_id,
                    "event_type": "teammate.run.requested",
                    "created_at": datetime.now(UTC),
                    "payload": {
                        "teammate_id": str(teammate.id),
                        "message_id": str(row.id),
                        "run_id": str(Uuid7.new()),
                        "request_id": f"team-message:{row.id}",
                    },
                },
            )

    def list(self, scope) -> list[TeamMessageView]:
        return [
            self._view(row)
            for row in TeamMessage.objects.using("session")
            .filter(
                research_task_id=scope.research_task_id,
                tenant_id=scope.tenant_id,
            )
            .order_by("created_at")
        ]
