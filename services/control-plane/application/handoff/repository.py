from __future__ import annotations

from datetime import datetime
from typing import Protocol
from uuid import UUID

from application.handoff.model import HandoffDocument, OutboxEvent
from application.session.model import Session


class HandoffRepository(Protocol):
    def add(self, document: HandoffDocument) -> HandoffDocument: ...

    def get(self, tenant_id: UUID, handoff_id: UUID) -> HandoffDocument | None: ...

    def get_for_from_session(
        self, tenant_id: UUID, from_session_id: UUID, handoff_id: UUID
    ) -> HandoffDocument | None: ...

    def find_by_idempotency_key(
        self, tenant_id: UUID, from_session_id: UUID, idempotency_key: str
    ) -> HandoffDocument | None: ...

    def list_outgoing(self, tenant_id: UUID, session_id: UUID) -> list[HandoffDocument]: ...

    def get_incoming(self, tenant_id: UUID, session_id: UUID) -> HandoffDocument | None: ...

    def commit_confirmation(
        self,
        *,
        handoff: HandoffDocument,
        from_session: Session,
        downstream_session: Session,
        outbox_event: OutboxEvent,
    ) -> tuple[HandoffDocument, Session]: ...


class OutboxRepository(Protocol):
    def add(self, event: OutboxEvent) -> OutboxEvent: ...

    def list_pending(self, limit: int = 50) -> list[OutboxEvent]: ...

    def mark_published(self, event_id: UUID, now: datetime) -> None: ...

    def record_failure(self, event_id: UUID, now: datetime) -> None: ...
