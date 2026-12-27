from __future__ import annotations

from datetime import datetime
from uuid import UUID

from application.handoff.model import HandoffDocument, OutboxEvent
from application.session.model import Session
from django.db import IntegrityError, transaction
from django.db.models import F

from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import HandoffDocument as HandoffDocumentRow
from adapter.db.session.models import OutboxEvent as OutboxEventRow
from adapter.db.session.models import Session as SessionRow


class DjangoHandoffRepository:
    @staticmethod
    def _from_row(row: HandoffDocumentRow) -> HandoffDocument:
        return HandoffDocument(
            id=row.id,
            schema_version=row.schema_version,
            tenant_id=row.tenant_id,
            from_session_id=row.from_session_id,
            to_session_id=row.to_session_id,
            from_stage=row.from_stage,
            to_stage=row.to_stage,
            instruction=row.instruction or "",
            prompt=row.prompt,
            payload=row.payload or {},
            artifact_refs=[str(ref) for ref in (row.artifact_refs or [])],
            suggested_skills=list(row.suggested_skills or []),
            redaction_notes=list(row.redaction_notes or []),
            context_report=dict(row.context_report or {}),
            status=row.status,
            created_by=row.created_by,
            created_at=row.created_at,
            confirmed_at=row.confirmed_at,
            idempotency_key=row.idempotency_key,
        )

    def add(self, document: HandoffDocument) -> HandoffDocument:
        row = HandoffDocumentRow.objects.using("session").create(
            id=document.id,
            schema_version=document.schema_version,
            tenant_id=document.tenant_id,
            from_session_id=document.from_session_id,
            to_session_id=document.to_session_id,
            from_stage=document.from_stage,
            to_stage=document.to_stage,
            instruction=document.instruction,
            prompt=document.prompt,
            payload=document.payload,
            artifact_refs=[UUID(ref) for ref in document.artifact_refs],
            suggested_skills=document.suggested_skills,
            redaction_notes=document.redaction_notes,
            context_report=document.context_report,
            status=document.status,
            created_by=document.created_by,
            created_at=document.created_at,
            confirmed_at=document.confirmed_at,
            idempotency_key=document.idempotency_key,
        )
        return self._from_row(row)

    def get(self, tenant_id: UUID, handoff_id: UUID) -> HandoffDocument | None:
        row = (
            HandoffDocumentRow.objects.using("session")
            .filter(tenant_id=tenant_id, id=handoff_id)
            .first()
        )
        return self._from_row(row) if row else None

    def get_for_from_session(
        self, tenant_id: UUID, from_session_id: UUID, handoff_id: UUID
    ) -> HandoffDocument | None:
        row = (
            HandoffDocumentRow.objects.using("session")
            .filter(tenant_id=tenant_id, from_session_id=from_session_id, id=handoff_id)
            .first()
        )
        return self._from_row(row) if row else None

    def find_by_idempotency_key(
        self, tenant_id: UUID, from_session_id: UUID, idempotency_key: str
    ) -> HandoffDocument | None:
        row = (
            HandoffDocumentRow.objects.using("session")
            .filter(
                tenant_id=tenant_id,
                from_session_id=from_session_id,
                idempotency_key=idempotency_key,
            )
            .first()
        )
        return self._from_row(row) if row else None

    def list_outgoing(self, tenant_id: UUID, session_id: UUID) -> list[HandoffDocument]:
        rows = (
            HandoffDocumentRow.objects.using("session")
            .filter(tenant_id=tenant_id, from_session_id=session_id)
            .order_by("created_at", "id")
        )
        return [self._from_row(row) for row in rows]

    def get_incoming(self, tenant_id: UUID, session_id: UUID) -> HandoffDocument | None:
        row = (
            HandoffDocumentRow.objects.using("session")
            .filter(
                tenant_id=tenant_id,
                to_session_id=session_id,
                status="confirmed",
            )
            .order_by("-confirmed_at", "-id")
            .first()
        )
        return self._from_row(row) if row else None

    def commit_confirmation(
        self,
        *,
        handoff: HandoffDocument,
        from_session: Session,
        downstream_session: Session,
        outbox_event: OutboxEvent,
    ) -> tuple[HandoffDocument, Session]:
        """Single transaction: confirm handoff, create downstream session, write outbox row."""
        try:
            return self._commit_in_transaction(
                handoff=handoff,
                downstream_session=downstream_session,
                outbox_event=outbox_event,
            )
        except IntegrityError:
            if handoff.idempotency_key is None:
                raise
            existing = self.find_by_idempotency_key(
                handoff.tenant_id, handoff.from_session_id, handoff.idempotency_key
            )
            if existing is None or existing.to_session_id is None:
                raise
            session = DjangoSessionRepository().get(
                handoff.tenant_id, existing.to_session_id
            )
            if session is None:
                raise
            return existing, session

    def _commit_in_transaction(
        self,
        *,
        handoff: HandoffDocument,
        downstream_session: Session,
        outbox_event: OutboxEvent,
    ) -> tuple[HandoffDocument, Session]:
        with transaction.atomic(using="session"):
            row = (
                HandoffDocumentRow.objects.using("session")
                .select_for_update()
                .get(tenant_id=handoff.tenant_id, id=handoff.id)
            )
            if row.status == "confirmed" and row.to_session_id is not None:
                existing = SessionRow.objects.using("session").get(
                    tenant_id=handoff.tenant_id, id=row.to_session_id
                )
                return self._from_row(row), DjangoSessionRepository._session_from_row(existing)
            if handoff.idempotency_key is not None:
                other = (
                    HandoffDocumentRow.objects.using("session")
                    .filter(
                        tenant_id=handoff.tenant_id,
                        from_session_id=handoff.from_session_id,
                        idempotency_key=handoff.idempotency_key,
                        status="confirmed",
                    )
                    .exclude(id=handoff.id)
                    .first()
                )
                if other is not None and other.to_session_id is not None:
                    existing = SessionRow.objects.using("session").get(
                        tenant_id=handoff.tenant_id, id=other.to_session_id
                    )
                    return self._from_row(other), DjangoSessionRepository._session_from_row(
                        existing
                    )
            DjangoSessionRepository().add(downstream_session)
            row.schema_version = handoff.schema_version
            row.from_stage = handoff.from_stage
            row.to_stage = handoff.to_stage
            row.instruction = handoff.instruction
            row.prompt = handoff.prompt
            row.payload = handoff.payload
            row.artifact_refs = [UUID(ref) for ref in handoff.artifact_refs]
            row.suggested_skills = handoff.suggested_skills
            row.redaction_notes = handoff.redaction_notes
            row.context_report = handoff.context_report
            row.status = handoff.status
            row.to_session_id = handoff.to_session_id
            row.idempotency_key = handoff.idempotency_key
            row.confirmed_at = handoff.confirmed_at
            row.save(
                using="session",
                update_fields=[
                    "schema_version",
                    "from_stage",
                    "to_stage",
                    "instruction",
                    "prompt",
                    "payload",
                    "artifact_refs",
                    "suggested_skills",
                    "redaction_notes",
                    "context_report",
                    "status",
                    "to_session_id",
                    "idempotency_key",
                    "confirmed_at",
                ],
            )
            OutboxEventRow.objects.using("session").create(
                id=outbox_event.id,
                tenant_id=outbox_event.tenant_id,
                aggregate_type=outbox_event.aggregate_type,
                aggregate_id=outbox_event.aggregate_id,
                event_type=outbox_event.event_type,
                payload=outbox_event.payload,
                status=outbox_event.status,
                attempts=outbox_event.attempts,
                created_at=outbox_event.created_at,
                published_at=outbox_event.published_at,
            )
        stored_session = DjangoSessionRepository().get(
            downstream_session.tenant_id, downstream_session.id
        )
        assert stored_session is not None
        return self._from_row(row), stored_session


class DjangoOutboxRepository:
    @staticmethod
    def _increment() -> object:
        return F("attempts") + 1

    @staticmethod
    def _from_row(row: OutboxEventRow) -> OutboxEvent:
        return OutboxEvent(
            id=row.id,
            tenant_id=row.tenant_id,
            aggregate_type=row.aggregate_type,
            aggregate_id=row.aggregate_id,
            event_type=row.event_type,
            payload=row.payload or {},
            status=row.status,
            attempts=row.attempts,
            created_at=row.created_at,
            published_at=row.published_at,
        )

    def add(self, event: OutboxEvent) -> OutboxEvent:
        row = OutboxEventRow.objects.using("session").create(
            id=event.id,
            tenant_id=event.tenant_id,
            aggregate_type=event.aggregate_type,
            aggregate_id=event.aggregate_id,
            event_type=event.event_type,
            payload=event.payload,
            status=event.status,
            attempts=event.attempts,
            created_at=event.created_at,
            published_at=event.published_at,
        )
        return self._from_row(row)

    def list_pending(self, limit: int = 50) -> list[OutboxEvent]:
        rows = OutboxEventRow.objects.using("session").filter(status="pending").order_by(
            "created_at", "id"
        )[:limit]
        return [self._from_row(row) for row in rows]

    def pending_count(self) -> int:
        return OutboxEventRow.objects.using("session").filter(status="pending").count()

    def mark_published(self, event_id: UUID, now: datetime) -> None:
        OutboxEventRow.objects.using("session").filter(id=event_id).update(
            status="published",
            published_at=now,
            attempts=DjangoOutboxRepository._increment(),
        )

    def record_failure(self, event_id: UUID, now: datetime) -> None:
        OutboxEventRow.objects.using("session").filter(id=event_id).update(
            attempts=DjangoOutboxRepository._increment()
        )
