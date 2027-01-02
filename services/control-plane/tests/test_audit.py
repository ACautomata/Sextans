from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from adapter.db.repositories import DjangoAuditRepository
from application.admin_identity.model import AdminAccount
from application.audit.model import (
    AuditAction,
    AuditContext,
    AuditEntry,
    AuditError,
    AuditForbidden,
    AuditOutcome,
    AuditQuery,
)
from application.audit.redaction import AuditRedactor
from application.audit.use_case import AuditRecorder, ListAuditLogs, PurgeAuditLogs
from application.identity.model import User
from django.core.management import call_command
from django.db import DatabaseError, connection
from django.test import override_settings

TENANT_A = UUID("11111111-1111-7111-8111-111111111111")
TENANT_B = UUID("22222222-2222-7222-8222-222222222222")


class InMemoryAuditRepository:
    def __init__(self) -> None:
        self.entries: list[AuditEntry] = []

    def append(self, entry: AuditEntry) -> None:
        self.entries.append(entry)

    def list_for_tenant(self, tenant_id, **kwargs):
        return [e for e in self.entries if e.tenant_id == tenant_id]

    def list_all(self, **kwargs):
        return list(self.entries)


class TestAudit:
    def make_user(self, role: str = "member", tenant_id: UUID = TENANT_A) -> User:
        return User(id=uuid4(), tenant_id=tenant_id, username="demo", role=role)

    def test_redactor_masks_credentials_but_keeps_token_usage(self) -> None:
        detail = {
            "password": "hunter2",
            "access_token": "eyJhbGciOi",
            "client_secret": "shh",
            "token_usage": {"prompt_tokens": 12, "completion_tokens": 4},
            "model": "qwen2.5-72b",
        }
        redacted = AuditRedactor.redact_detail(detail)
        assert redacted["password"] == "[REDACTED]"
        assert redacted["access_token"] == "[REDACTED]"
        assert redacted["client_secret"] == "[REDACTED]"
        assert redacted["token_usage"] == {"prompt_tokens": 12, "completion_tokens": 4}
        assert redacted["model"] == "qwen2.5-72b"

    def test_redactor_masks_personal_information(self) -> None:
        redacted = AuditRedactor.redact_detail(
            {"email": "alice@example.com", "phone": "13800138000", "display_name": "张三"}
        )
        assert redacted["email"] == "a***@example.com"
        assert redacted["phone"] == "138****8000"
        assert redacted["display_name"] == "张***"

    def test_redactor_drops_business_payloads(self) -> None:
        secret_smiles = "CC(=O)Oc1ccccc1C(=O)O"
        secret_recipe = "高镍三元配方-内部机密"
        detail = {
            "content": secret_recipe,
            "prompt": "完整提示词",
            "smiles": secret_smiles,
            "formulation": {"components": [{"name": secret_recipe}]},
            "tool": {"name": "compute_properties", "input": {"smiles": secret_smiles}},
            "reason": "超出当前阶段允许的工具范围",
        }
        redacted = AuditRedactor.redact_detail(detail)
        serialized = json.dumps(redacted, ensure_ascii=False)
        assert secret_smiles not in serialized
        assert secret_recipe not in serialized
        assert "完整提示词" not in serialized
        assert redacted["tool"] == {"name": "compute_properties"}
        assert redacted["reason"] == "超出当前阶段允许的工具范围"

    def test_redactor_keeps_phone_shaped_digit_runs_inside_digests(self) -> None:
        digest = "7c22a77b878e" + "0" * 25 + "1f7be1d14843979357fafec08f0"
        redacted = AuditRedactor.redact_detail(
            {
                "content_hash": digest,
                "reason": f"digest {digest} phone 13800138000",
            }
        )
        assert redacted["content_hash"] == digest
        assert digest in redacted["reason"]
        assert "13800138000" not in redacted["reason"]
        assert "138****8000" in redacted["reason"]

    def test_redactor_masks_free_text_credentials_and_contacts(self) -> None:
        redacted = AuditRedactor.redact_detail(
            {"reason": "login failed for alice@example.com password=hunter2 Bearer abc.def"}
        )
        reason = redacted["reason"]
        assert "alice@example.com" not in reason
        assert "hunter2" not in reason
        assert "abc.def" not in reason
        assert "a***@example.com" in reason

    def test_recorder_redacts_and_attaches_request_context(self) -> None:
        repo = InMemoryAuditRepository()
        recorder = AuditRecorder(repo).with_context(
            AuditContext(request_id="req-1", ip="10.0.0.1", user_agent="pytest")
        )
        entry = recorder.record(
            tenant_id=TENANT_A,
            actor_id=uuid4(),
            action=AuditAction.MESSAGE_SENT,
            resource_type="session",
            resource_id=uuid4(),
            detail={"content": "机密配方", "seq": 1},
        )
        assert entry.request_id == "req-1"
        assert entry.ip == "10.0.0.1"
        assert entry.detail == {"seq": 1}
        assert repo.entries == [entry]

    def test_recorder_supports_tool_call_review_audit_for_review_module(self) -> None:
        repo = InMemoryAuditRepository()
        entry = AuditRecorder(repo).record(
            tenant_id=TENANT_A,
            actor_id=uuid4(),
            action=AuditAction.TOOL_CALL_REVIEWED,
            resource_type="tool_call",
            resource_id=uuid4(),
            detail={
                "review_result": "escalate",
                "reason": "超出当前阶段允许的工具范围",
                "model": "qwen2.5-72b",
                "token_usage": {"prompt_tokens": 30, "completion_tokens": 5},
                "prompt": "完整提示词",
                "input": {"smiles": "CCO"},
            },
        )
        assert entry.action == "tool_call.reviewed"
        assert entry.detail["review_result"] == "escalate"
        assert entry.detail["reason"] == "超出当前阶段允许的工具范围"
        assert entry.detail["model"] == "qwen2.5-72b"
        assert entry.detail["token_usage"] == {"prompt_tokens": 30, "completion_tokens": 5}
        assert "prompt" not in entry.detail
        assert "input" not in entry.detail

    def test_audit_actions_cover_tool_review_without_retired_handoff_actions(self) -> None:
        assert AuditAction.TOOL_CALL_REVIEWED == "tool_call.reviewed"
        assert not any(action.name.startswith("HANDOFF_") for action in AuditAction)

    def test_audit_query_rejects_a_reversed_time_range(self) -> None:
        start = datetime(2026, 1, 1, tzinfo=UTC)
        with pytest.raises(AuditError):
            AuditQuery(created_from=start + timedelta(hours=1), created_to=start)
        query = AuditQuery(created_from=start, created_to=start)
        assert query.created_from == query.created_to == start

    def test_list_audit_logs_requires_an_active_admin_account(self) -> None:
        repo = InMemoryAuditRepository()
        repo.entries.append(
            AuditEntry(tenant_id=TENANT_A, actor_id=None, action="auth.login")
        )
        inactive = AdminAccount(
            id=uuid4(), username="admin", password_hash="x", is_active=False
        )
        with pytest.raises(AuditForbidden):
            ListAuditLogs(repo).execute(inactive)
        active = AdminAccount(id=uuid4(), username="admin", password_hash="x")
        assert len(ListAuditLogs(repo).execute(active)) == 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_event_audit_is_scoped_by_tenant_and_action_while_requests_stay_unique(self) -> None:
        repo = DjangoAuditRepository()
        recorder = AuditRecorder(repo)
        for tenant_id in (TENANT_A, TENANT_B):
            for action in (AuditAction.TOOL_CALL_REVIEWED, AuditAction.TOOL_CALL_COMPLETED):
                recorder.record(
                    tenant_id=tenant_id, actor_id=None, action=action, event_id="same-event"
                )
            assert sorted(row.action for row in repo.list_for_tenant(tenant_id)) == [
                "tool_call.completed",
                "tool_call.reviewed",
            ]

        request = recorder.with_context(AuditContext(request_id="one-request"))
        for _ in range(2):
            request.record(tenant_id=TENANT_A, actor_id=None, action=AuditAction.LOGIN)
        entries = repo.list_for_tenant(TENANT_A, action="auth.login")
        assert len({entry.id for entry in entries}) == 2

    @pytest.mark.django_db(databases=["default", "session"])
    def test_audit_log_is_append_only_in_database(self) -> None:
        repo = DjangoAuditRepository()
        entry = AuditRecorder(repo).record(
            tenant_id=TENANT_A,
            actor_id=uuid4(),
            action=AuditAction.SESSION_CREATED,
            resource_type="session",
            resource_id=uuid4(),
        )
        with pytest.raises(DatabaseError), connection.cursor() as cursor:
            cursor.execute("UPDATE audit_log SET action = 'tampered' WHERE id = %s", [entry.id])
        with pytest.raises(DatabaseError), connection.cursor() as cursor:
            cursor.execute("DELETE FROM audit_log WHERE id = %s", [entry.id])
        assert [e.id for e in repo.list_for_tenant(TENANT_A)] == [entry.id]

    @pytest.mark.django_db(databases=["default", "session"])
    def test_audit_repository_filters_by_tenant_and_query(self) -> None:
        repo = DjangoAuditRepository()
        recorder = AuditRecorder(repo)
        session_id = uuid4()
        now = datetime(2026, 1, 1, tzinfo=UTC)
        for index in range(3):
            recorder.record(
                tenant_id=TENANT_A,
                actor_id=uuid4(),
                action=AuditAction.MESSAGE_SENT if index < 2 else AuditAction.SESSION_CREATED,
                resource_type="session",
                resource_id=session_id,
                outcome=AuditOutcome.SUCCESS,
                now=now + timedelta(seconds=index),
            )
        recorder.record(
            tenant_id=TENANT_B,
            actor_id=uuid4(),
            action=AuditAction.MESSAGE_SENT,
            resource_type="session",
            resource_id=session_id,
            now=now,
        )

        all_a = repo.list_for_tenant(TENANT_A)
        assert len(all_a) == 3
        assert all(e.tenant_id == TENANT_A for e in all_a)
        assert [e.created_at for e in all_a] == sorted(
            [e.created_at for e in all_a], reverse=True
        )

        messages = repo.list_for_tenant(TENANT_A, action=AuditAction.MESSAGE_SENT)
        assert len(messages) == 2
        assert all(e.action == "message.sent" for e in messages)

        page = repo.list_for_tenant(TENANT_A, limit=1, offset=1)
        assert len(page) == 1
        assert page[0].id == all_a[1].id

    @pytest.mark.django_db(databases=["default", "session"])
    def test_audit_repository_filters_by_time_range(self) -> None:
        repo = DjangoAuditRepository()
        recorder = AuditRecorder(repo)
        base = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        entries = [
            recorder.record(
                tenant_id=TENANT_A,
                actor_id=uuid4(),
                action=AuditAction.LOGIN,
                now=base + timedelta(hours=index),
            )
            for index in range(3)
        ]

        window = [entries[2].id, entries[1].id]
        for listed in (
            repo.list_for_tenant(
                TENANT_A,
                created_from=base + timedelta(hours=1),
                created_to=base + timedelta(hours=2),
            ),
            repo.list_all(
                created_from=base + timedelta(hours=1),
                created_to=base + timedelta(hours=2),
            ),
        ):
            assert [entry.id for entry in listed] == window

        after = repo.list_for_tenant(TENANT_A, created_from=base + timedelta(hours=2))
        assert [entry.id for entry in after] == [entries[2].id]
        before = repo.list_for_tenant(TENANT_A, created_to=base)
        assert [entry.id for entry in before] == [entries[0].id]

    @pytest.mark.django_db(databases=["default", "session"])
    def test_list_audit_logs_for_an_admin_account_spans_all_tenants(self) -> None:
        repo = DjangoAuditRepository()
        recorder = AuditRecorder(repo)
        other = recorder.record(
            tenant_id=TENANT_B,
            actor_id=uuid4(),
            action=AuditAction.LOGIN,
        )
        own = recorder.record(
            tenant_id=TENANT_A,
            actor_id=uuid4(),
            action=AuditAction.LOGIN,
        )
        admin = AdminAccount(id=uuid4(), username="admin", password_hash="x")
        entries = ListAuditLogs(repo).execute(admin, AuditQuery(action="auth.login"))
        assert {e.id for e in entries} == {own.id, other.id}

    @pytest.mark.django_db(databases=["default", "session"])
    def test_purge_audit_logs_removes_only_entries_past_retention(self) -> None:
        repo = DjangoAuditRepository()
        recorder = AuditRecorder(repo)
        now = datetime.now(UTC)
        old = recorder.record(
            tenant_id=TENANT_A,
            actor_id=uuid4(),
            action=AuditAction.LOGIN,
            now=now - timedelta(days=200),
        )
        recent = recorder.record(
            tenant_id=TENANT_A,
            actor_id=uuid4(),
            action=AuditAction.LOGIN,
            now=now - timedelta(days=10),
        )

        with override_settings(AUDIT_RETENTION_DAYS=180):
            call_command("purge_audit_logs")

        remaining = {entry.id for entry in repo.list_for_tenant(TENANT_A)}
        assert old.id not in remaining
        assert recent.id in remaining

    @pytest.mark.django_db(databases=["default", "session"])
    def test_purge_audit_logs_command_honors_days_override(self) -> None:
        repo = DjangoAuditRepository()
        recorder = AuditRecorder(repo)
        now = datetime.now(UTC)
        old = recorder.record(
            tenant_id=TENANT_A,
            actor_id=uuid4(),
            action=AuditAction.LOGIN,
            now=now - timedelta(days=45),
        )
        recent = recorder.record(
            tenant_id=TENANT_A,
            actor_id=uuid4(),
            action=AuditAction.LOGIN,
            now=now - timedelta(days=5),
        )

        call_command("purge_audit_logs", "--days", "30")

        remaining = {entry.id for entry in repo.list_for_tenant(TENANT_A)}
        assert old.id not in remaining
        assert recent.id in remaining

    def test_purge_audit_logs_rejects_non_positive_retention(self) -> None:
        with pytest.raises(ValueError):
            PurgeAuditLogs(InMemoryAuditRepository()).execute(0)
