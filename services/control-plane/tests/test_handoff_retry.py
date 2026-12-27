from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import HandoffDocument as HandoffDocumentRow
from adapter.db.session.models import OutboxEvent as OutboxEventRow
from adapter.db.session.models import Session as SessionRow
from adapter.events.consumer import EventConsumer
from application.session.model import (
    HistoricalSessionReadOnly,
    Session,
    SessionNotWritable,
)
from django.contrib.auth.hashers import make_password
from django.test import Client
from sextans.contracts import SSEEvent, SSEEventType

PROMPT = "基于上游候选分子筛选配方。"


class TestHandoffRetry:
    def create_tenant(self) -> TenantRow:
        return TenantRow.objects.using("default").create(
            name="演示租户", slug=f"demo-{uuid4().hex[:8]}"
        )

    def create_user(self, role: str, tenant: TenantRow) -> UserRow:
        return UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"user-{uuid4().hex[:8]}",
            role=role,
            email=f"{uuid4().hex[:6]}@example.com",
            password_hash=make_password("demo1234"),
        )

    def login_client(self, client: Client, user: UserRow) -> None:
        session = client.session
        session["user_id"] = str(user.id)
        session.save()

    def create_downstream_session(self, user: UserRow) -> tuple[Session, UUID]:
        now = datetime.now(UTC)
        handoff_id = uuid4()
        upstream = Session(
            id=uuid4(),
            tenant_id=user.tenant_id,
            user_id=user.id,
            stage=None,
            kind="research_task",
            title="上游分子会话",
            status="active",
            depth=0,
            created_at=now,
            updated_at=now,
        )
        DjangoSessionRepository().add(upstream)
        upstream_id = upstream.id
        session = Session(
            id=uuid4(),
            tenant_id=user.tenant_id,
            user_id=user.id,
            stage=None,
            kind="research_task",
            title="下游配方会话",
            status="initializing",
            depth=1,
            created_at=now,
            updated_at=now,
            parent_session_id=upstream_id,
            handoff_id=handoff_id,
        )
        DjangoSessionRepository().add(session)
        HandoffDocumentRow.objects.using("session").create(
            id=handoff_id,
            tenant_id=user.tenant_id,
            from_session_id=upstream_id,
            to_session_id=session.id,
            from_stage="molecule",
            to_stage="formulation",
            instruction="优先成膜",
            prompt=PROMPT,
            payload={"candidates": [{"molecule_id": "M-001"}]},
            artifact_refs=[],
            suggested_skills=["formulation_screening"],
            redaction_notes=[],
            status="confirmed",
            created_by=user.id,
            created_at=now,
            confirmed_at=now,
            idempotency_key=f"handoff-{handoff_id}",
        )
        OutboxEventRow.objects.using("session").create(
            id=uuid4(),
            tenant_id=user.tenant_id,
            aggregate_type="handoff",
            aggregate_id=handoff_id,
            event_type="handoff.confirmed",
            payload={},
            status="pending",
            attempts=0,
            created_at=now,
        )
        return session, handoff_id

    @staticmethod
    def status_event(event_id: str, session_id: str, tenant_id: str, run_id: str, status: str):
        return SSEEvent(
            id=event_id,
            type=SSEEventType.SESSION_STATUS,
            session_id=session_id,
            data={"tenant_id": tenant_id, "run_id": run_id, "status": status},
            created_at=datetime.now(UTC),
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_consumer_marks_failed_initialization_and_retry_entry_reinitializes(self) -> None:
        member = self.create_user("member", self.create_tenant())
        session, handoff_id = self.create_downstream_session(member)
        session_id = str(session.id)
        tenant_id = str(member.tenant_id)
        consumer = EventConsumer(group=f"handoff-retry-{uuid4().hex[:8]}")
        events = (
            self.status_event("evt-running", session_id, tenant_id, "run-init", "running"),
            SSEEvent(
                id="evt-error",
                type=SSEEventType.ERROR,
                session_id=session_id,
                data={
                    "tenant_id": tenant_id,
                    "run_id": "run-init",
                    "code": "INTERNAL",
                    "message": "首轮失败",
                },
                created_at=datetime.now(UTC),
            ),
            self.status_event("evt-idle", session_id, tenant_id, "run-init", "idle"),
            self.status_event(
                "evt-failed", session_id, tenant_id, "run-init", "initializing_failed"
            ),
        )
        for event in events:
            consumer.handle_event(event)

        failed = SessionRow.objects.using("session").get(id=session.id)
        assert failed.status == "initializing_failed"
        assert failed.run_state == "idle"
        assert failed.active_run_id is None

        client = Client()
        self.login_client(client, member)
        retry = client.post(f"/api/sessions/{session.id}/handoff/retry")
        assert retry.status_code == 202
        assert retry.json()["session"]["id"] == session_id
        assert retry.json()["session"]["status"] == "initializing"

        row = SessionRow.objects.using("session").get(id=session.id)
        assert row.status == "initializing"
        assert row.last_run_id is None
        handoff = HandoffDocumentRow.objects.using("session").get(id=handoff_id)
        assert handoff.status == "confirmed"
        assert handoff.prompt == PROMPT
        outbox = list(
            OutboxEventRow.objects.using("session").filter(aggregate_id=handoff_id)
        )
        assert len(outbox) == 2
        payloads = [event.payload for event in outbox if event.payload.get("handoff_id")]
        assert len(payloads) == 1
        assert payloads[0]["handoff_id"] == str(handoff_id)
        assert payloads[0]["to_session_id"] == session_id
        assert payloads[0]["prompt"] == PROMPT

        # Retrying an already active session is a no-op and adds no outbox event.
        SessionRow.objects.using("session").filter(id=session.id).update(status="active")
        noop = client.post(f"/api/sessions/{session.id}/handoff/retry")
        assert noop.status_code == 202
        assert noop.json()["session"]["status"] == "active"
        assert OutboxEventRow.objects.using("session").filter(aggregate_id=handoff_id).count() == 2

        SessionRow.objects.using("session").filter(id=session.id).update(status="archived")
        archived = client.post(f"/api/sessions/{session.id}/handoff/retry")
        assert archived.status_code == 409

    @pytest.mark.django_db(databases=["default", "session"])
    def test_redelivered_initialization_failure_cannot_demote_a_retried_session(self) -> None:
        member = self.create_user("member", self.create_tenant())
        session, _handoff_id = self.create_downstream_session(member)
        session_id = str(session.id)
        tenant_id = str(member.tenant_id)
        consumer = EventConsumer(group=f"handoff-retry-{uuid4().hex[:8]}")
        failed_event = self.status_event(
            "evt-failed", session_id, tenant_id, "run-init", "initializing_failed"
        )
        for event in (
            self.status_event("evt-running", session_id, tenant_id, "run-init", "running"),
            self.status_event("evt-idle", session_id, tenant_id, "run-init", "idle"),
            failed_event,
        ):
            consumer.handle_event(event)
        row = SessionRow.objects.using("session").get(id=session.id)
        assert row.status == "initializing_failed"
        assert row.last_run_id == "run-init"

        client = Client()
        self.login_client(client, member)
        retry = client.post(f"/api/sessions/{session.id}/handoff/retry")
        assert retry.status_code == 202
        row = SessionRow.objects.using("session").get(id=session.id)
        assert row.status == "initializing"
        assert row.last_run_id is None

        # Crash-redelivery while the retry is still queued must leave it initializing.
        consumer.handle_event(failed_event)
        row = SessionRow.objects.using("session").get(id=session.id)
        assert row.status == "initializing"
        assert row.run_state == "idle"

        # The retry run starts; the old failure must not demote it.
        consumer.handle_event(
            self.status_event("evt-retry-running", session_id, tenant_id, "run-retry", "running")
        )
        consumer.handle_event(failed_event)
        row = SessionRow.objects.using("session").get(id=session.id)
        assert row.status == "active"
        assert row.run_state == "running"
        assert row.active_run_id == "run-retry"

        # The retry completes; redelivery must leave the active session untouched.
        consumer.handle_event(
            self.status_event("evt-retry-idle", session_id, tenant_id, "run-retry", "idle")
        )
        consumer.handle_event(failed_event)
        row = SessionRow.objects.using("session").get(id=session.id)
        assert row.status == "active"
        assert row.run_state == "idle"
        assert row.active_run_id is None
        assert row.last_run_id == "run-retry"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_declined_retry_idle_status_activates_initializing_session(self) -> None:
        member = self.create_user("member", self.create_tenant())
        session, _handoff_id = self.create_downstream_session(member)
        session_id = str(session.id)
        tenant_id = str(member.tenant_id)
        consumer = EventConsumer(group=f"handoff-retry-{uuid4().hex[:8]}")
        for event in (
            self.status_event("evt-running", session_id, tenant_id, "run-init", "running"),
            self.status_event("evt-idle", session_id, tenant_id, "run-init", "idle"),
            self.status_event(
                "evt-failed", session_id, tenant_id, "run-init", "initializing_failed"
            ),
        ):
            consumer.handle_event(event)

        client = Client()
        self.login_client(client, member)
        retry = client.post(f"/api/sessions/{session.id}/handoff/retry")
        assert retry.status_code == 202
        assert SessionRow.objects.using("session").get(id=session.id).status == "initializing"

        # The runtime declines the retry because the thread already finished
        # initializing and emits a terminal idle status for its declined run.
        consumer.handle_event(
            self.status_event("evt-declined", session_id, tenant_id, "run-declined", "idle")
        )
        row = SessionRow.objects.using("session").get(id=session.id)
        assert row.status == "active"
        assert row.run_state == "idle"
        assert row.active_run_id is None
        assert row.last_run_id == "run-declined"

        # A duplicate declined status on the now-active session is ignored.
        consumer.handle_event(
            self.status_event("evt-declined-dup", session_id, tenant_id, "run-declined", "idle")
        )
        assert SessionRow.objects.using("session").get(id=session.id).status == "active"


class TestSessionRetryPolicy:
    def make_session(
        self,
        *,
        status: str = "initializing_allowed",
        kind: str = "research_task",
        read_only: bool = False,
    ) -> Session:
        now = datetime.now(UTC)
        return Session(
            id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage=None if kind == "research_task" else "molecule",
            kind=kind,
            title="下游配方会话",
            status="initializing" if status == "initializing_allowed" else status,
            depth=1,
            created_at=now,
            updated_at=now,
            read_only=read_only,
        )

    @pytest.mark.parametrize("status", ["initializing", "initializing_failed"])
    def test_initializing_states_may_retry(self, status: str) -> None:
        assert self.make_session(status=status).retry_handoff_initialization() is True

    def test_active_session_needs_no_retry(self) -> None:
        assert self.make_session(status="active").retry_handoff_initialization() is False

    def test_archived_session_is_not_writable(self) -> None:
        with pytest.raises(SessionNotWritable, match="archived"):
            self.make_session(status="archived").retry_handoff_initialization()

    def test_read_only_session_is_not_writable(self) -> None:
        with pytest.raises(SessionNotWritable, match="initializing"):
            self.make_session(read_only=True).retry_handoff_initialization()

    def test_legacy_stage_session_is_read_only(self) -> None:
        with pytest.raises(HistoricalSessionReadOnly):
            self.make_session(kind="legacy_stage").retry_handoff_initialization()
