from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.management.commands import consume_events
from adapter.db.session.models import AuditLog as AuditLogRow
from adapter.events.consumer import EventConsumer
from application.audit.use_case import AuditRecorder
from application.session.model import Session
from django.contrib.auth.hashers import make_password
from django.core.management import call_command
from django.test import Client
from sextans.contracts import SSEEvent, SSEEventType


class SpyConsumer:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs

    @property
    def redis_client(self):
        return None

    def run_forever(self) -> None:
        return None


class SpyEndpoint:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs

    def start(self) -> SpyEndpoint:
        return self

    def stop(self) -> None:
        return None


class TestConsumerAudit:
    def create_tenant(self) -> TenantRow:
        return TenantRow.objects.using("default").create(
            name="演示租户", slug=f"demo-{uuid4().hex[:8]}"
        )

    def create_user(self, role: str, tenant: TenantRow, password: str | None = None) -> UserRow:
        return UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"user-{uuid4().hex[:8]}",
            role=role,
            email=f"{uuid4().hex[:6]}@example.com",
            password_hash=make_password(password) if password else "not-a-real-hash",
        )

    def login_client(self, client: Client, user: UserRow) -> None:
        session = client.session
        session["user_id"] = str(user.id)
        session.save()

    def create_session(self, user: UserRow) -> Session:
        session = Session.create(
            tenant_id=user.tenant_id,
            user_id=user.id,
            title="审计测试会话",
            now=datetime.now(UTC),
        )
        DjangoSessionRepository().add(session)
        return session

    def make_event(self,
        session: Session,
        event_type: SSEEventType,
        data: dict,
        event_id: str,
    ) -> SSEEvent:
        return SSEEvent(
            id=event_id,
            type=event_type,
            session_id=str(session.id),
            data={"tenant_id": str(session.tenant_id), **data},
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_default_consumer_persists_review_and_failure_audit_for_admin_api(self) -> None:
        tenant = self.create_tenant()
        other_tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        admin = self.create_user("admin", tenant)
        other_admin = self.create_user("admin", other_tenant)
        session = self.create_session(member)
        artifact_id = uuid4()
        consumer = EventConsumer(group="test-group")

        metadata = {
            "tool_call_id": "call-1",
            "tool_name": "search_compounds",
            "mcp_server": "compound",
            "input": {"query": "成膜添加剂"},
        }
        consumer.handle_event(
            self.make_event(
                session,
                SSEEventType.REVIEW_DECIDED,
                {
                    **metadata,
                    "decision": "escalate",
                    "reason": "批量检索需您确认",
                    "rule": "classifier",
                    "review_mode": "auto",
                },
                "evt-review",
            )
        )
        consumer.handle_event(
            self.make_event(
                session,
                SSEEventType.INTERRUPT_REQUESTED,
                {
                    "run_id": "run-1",
                    "interrupt_id": "gate-1",
                    "reviews": [
                        {
                            **metadata,
                            "reason": "批量检索需您确认",
                        }
                    ],
                },
                "evt-interrupt-requested",
            )
        )
        consumer.handle_event(
            self.make_event(
                session,
                SSEEventType.INTERRUPT_RESOLVED,
                {
                    "interrupt_id": "gate-1",
                    "action": "confirm",
                    "decisions": [
                        {
                            "tenant_id": str(tenant.id),
                            **metadata,
                            "decision": "allow",
                            "reason": "用户已确认",
                            "rule": "human_confirm",
                            "review_mode": "auto",
                        }
                    ],
                },
                "evt-interrupt-resolved",
            )
        )
        consumer.handle_event(
            self.make_event(
                session,
                SSEEventType.ARTIFACT_CREATED,
                {
                    "artifact_id": str(artifact_id),
                    "artifact_type": "molecule_candidates",
                    "title": "候选分子（1 个）",
                    "summary": "已按指标排序",
                    "payload": {"candidates": []},
                    "refs": [str(artifact_id)],
                    "tool_call_id": "call-1",
                },
                "evt-artifact",
            )
        )
        consumer.handle_event(
            self.make_event(
                session,
                SSEEventType.ERROR,
                {
                    "run_id": "run-1",
                    "code": "TIMEOUT",
                    "message": "回复生成超时，请重试",
                },
                "evt-error",
            )
        )

        expected_actions = {
            "tool_call.reviewed",
            "review.interrupt_requested",
            "review.interrupt_resolved",
            "artifact.created",
            "run.failed",
        }
        rows = list(AuditLogRow.objects.using("session").filter(tenant_id=tenant.id))
        assert expected_actions <= {row.action for row in rows}
        by_action = {row.action: row for row in rows}
        assert by_action["run.failed"].outcome == "error"
        assert by_action["run.failed"].resource_type == "session"
        assert by_action["run.failed"].resource_id == session.id
        assert by_action["artifact.created"].resource_id == artifact_id
        assert by_action["tool_call.reviewed"].resource_type == "tool_call"
        assert by_action["tool_call.reviewed"].resource_id is not None

        admin_client = Client()
        self.login_client(admin_client, admin)
        listed = admin_client.get("/api/admin/audit-logs?limit=200")
        assert listed.status_code == 200
        entries = listed.json()["entries"]
        assert expected_actions <= {entry["action"] for entry in entries}
        assert all(entry["tenant_id"] == str(tenant.id) for entry in entries)

        other_client = Client()
        self.login_client(other_client, other_admin)
        other_entries = other_client.get("/api/admin/audit-logs?limit=200").json()["entries"]
        assert not (expected_actions & {entry["action"] for entry in other_entries})

    @pytest.mark.django_db(databases=["default", "session"])
    def test_consume_events_command_uses_database_audit_recorder(self, monkeypatch) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session(member)
        created: list[SpyConsumer] = []

        def build_consumer(**kwargs):
            consumer = SpyConsumer(**kwargs)
            created.append(consumer)
            return consumer

        monkeypatch.setattr(consume_events, "EventConsumer", build_consumer)
        monkeypatch.setattr(consume_events, "WorkerHealthEndpoint", SpyEndpoint)
        call_command("consume_events")

        audit = created[0].kwargs.get("audit")
        assert isinstance(audit, AuditRecorder)
        audit.record(
            tenant_id=tenant.id,
            actor_id=None,
            action="run.failed",
            outcome="error",
            resource_type="session",
            resource_id=session.id,
        )
        assert AuditLogRow.objects.using("session").filter(
            tenant_id=tenant.id, action="run.failed"
        ).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_resume_interrupt_api_records_human_decision_and_actor(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        admin = self.create_user("admin", tenant)
        session = self.create_session(member)
        repo = DjangoSessionRepository()
        now = datetime.now(UTC)
        repo.claim_run(member.tenant_id, session.id, now)
        repo.set_active_run(member.tenant_id, session.id, "run-1", now)
        repo.set_run_state(
            member.tenant_id,
            session.id,
            "interrupted",
            now,
            expected_active_run_id="run-1",
            expected_states=("running",),
        )
        client = Client()
        self.login_client(client, member)

        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            gateway.return_value.resume.return_value = "run-2"
            response = client.post(
                f"/api/sessions/{session.id}/interrupts/gate-1/resume",
                data=json.dumps({"action": "edit", "args": {"top_k": 3}}),
                content_type="application/json",
                HTTP_IDEMPOTENCY_KEY="idem-1",
            )
        assert response.status_code == 202

        entry = AuditLogRow.objects.using("session").get(
            tenant_id=tenant.id, action="review.decided"
        )
        assert entry.actor_id == member.id
        assert entry.resource_type == "session"
        assert entry.resource_id == session.id
        assert entry.outcome == "success"
        assert entry.detail == {"interrupt_id": "gate-1", "action": "edit"}
        assert "top_k" not in json.dumps(entry.detail)

        admin_client = Client()
        self.login_client(admin_client, admin)
        listed = admin_client.get("/api/admin/audit-logs?action=review.decided")
        assert listed.status_code == 200
        assert [e["actor_id"] for e in listed.json()["entries"]] == [str(member.id)]
