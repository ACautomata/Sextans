from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from application.events.model import EventInput, EventReceiptFactory, ReceivedEvent
from django.db import transaction
from django.db.models import Max
from sextans_contracts import EventActor, EventEnvelope

from adapter.db.session.models import InboxReceipt, Session, TaskEvent


class DjangoEventRepository:
    @staticmethod
    def _envelope(row: TaskEvent) -> EventEnvelope:
        return EventEnvelope(
            schema_version=row.schema_version,
            event_id=row.event_id,
            research_task_id=row.task_id,
            actor=EventActor(kind=row.actor_kind, id=row.actor_id),
            sequence=row.sequence,
            causal_id=row.causal_id,
            correlation_id=row.correlation_id,
            occurred_at=row.occurred_at,
            type=row.event_type,
            payload=row.payload or {},
        )

    def receive(self, event: EventInput) -> ReceivedEvent:
        with transaction.atomic(using="session"):
            existing = TaskEvent.objects.using("session").filter(event_id=event.event_id).first()
            if existing is not None:
                return ReceivedEvent(self._envelope(existing), duplicate=True)
            task = Session.objects.using("session").select_for_update().get(id=event.research_task_id)
            sequence = (
                TaskEvent.objects.using("session")
                .filter(task_id=task.id)
                .aggregate(last=Max("sequence"))["last"]
                or 0
            ) + 1
            envelope = EventReceiptFactory.envelope(event, sequence)
            row = TaskEvent.objects.using("session").create(
                event_id=envelope.event_id,
                tenant_id=task.tenant_id,
                task_id=task.id,
                actor_kind=envelope.actor.kind,
                actor_id=envelope.actor.id,
                sequence=envelope.sequence,
                causal_id=envelope.causal_id,
                correlation_id=envelope.correlation_id,
                occurred_at=envelope.occurred_at,
                schema_version=envelope.schema_version,
                event_type=envelope.type,
                payload=envelope.payload,
                received_at=datetime.now(UTC),
            )
            InboxReceipt.objects.using("session").create(
                event_id=row.event_id,
                tenant_id=task.tenant_id,
                task_id=task.id,
                received_at=datetime.now(UTC),
            )
        return ReceivedEvent(envelope)

    def events_for_task(self, task_id: UUID) -> list[EventEnvelope]:
        rows = TaskEvent.objects.using("session").filter(task_id=task_id).order_by("sequence")
        return [self._envelope(row) for row in rows]
