from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import AuditLog as AuditLogRow
from application.session.model import Session
from django.contrib.auth.hashers import make_password
from django.test import Client


def create_tenant(slug: str | None = None) -> TenantRow:
    return TenantRow.objects.using("default").create(
        name="演示租户", slug=slug or f"demo-{uuid4().hex[:8]}"
    )


def create_user(
    role: str = "member",
    tenant: TenantRow | None = None,
    username: str | None = None,
    password: str | None = None,
) -> UserRow:
    tenant = tenant or create_tenant()
    return UserRow.objects.using("default").create(
        tenant=tenant,
        username=username or f"user-{uuid4().hex[:8]}",
        role=role,
        email=f"{uuid4().hex[:6]}@example.com",
        password_hash=make_password(password) if password else "not-a-real-hash",
    )


def login_client(client: Client, user: UserRow) -> None:
    session = client.session
    session["user_id"] = str(user.id)
    session.save()


def create_session_row(user: UserRow, status: str = "active") -> Session:
    session = Session.create(
        tenant_id=user.tenant_id,
        user_id=user.id,
        stage="molecule",
        title="会话",
        now=datetime.now(UTC),
    )
    if status != "active":
        session = Session(**{**session.__dict__, "status": status})
    DjangoSessionRepository().add(session)
    return session


def post_json(client: Client, url: str, payload: dict, **extra):
    return client.post(url, data=json.dumps(payload), content_type="application/json", **extra)


@pytest.mark.django_db(databases=["default", "session"])
def test_member_sees_only_own_sessions_and_cannot_read_others() -> None:
    tenant = create_tenant()
    member_a = create_user("member", tenant)
    member_b = create_user("member", tenant)

    client_a = Client()
    login_client(client_a, member_a)
    created = post_json(client_a, "/api/sessions", {"stage": "molecule", "title": "A 的会话"})
    assert created.status_code == 201
    session_id = created.json()["session"]["id"]

    listed_a = client_a.get("/api/sessions")
    assert [s["id"] for s in listed_a.json()["sessions"]] == [session_id]

    client_b = Client()
    login_client(client_b, member_b)
    assert client_b.get("/api/sessions").json()["sessions"] == []
    denied = client_b.get(f"/api/sessions/{session_id}")
    assert denied.status_code == 403
    assert denied.json()["code"] == "FORBIDDEN"

    entry = (
        AuditLogRow.objects.using("session")
        .filter(action="permission.denied", actor_id=member_b.id)
        .get()
    )
    assert str(entry.resource_id) == session_id
    assert entry.detail["reason"] == "not_session_owner"


@pytest.mark.django_db(databases=["default", "session"])
def test_admin_sees_all_tenant_sessions_but_not_other_tenants() -> None:
    tenant = create_tenant()
    member_a = create_user("member", tenant)
    member_b = create_user("member", tenant)
    admin = create_user("admin", tenant)
    other_tenant = create_tenant()
    other_member = create_user("member", other_tenant)

    session_a = create_session_row(member_a)
    session_b = create_session_row(member_b)
    session_other = create_session_row(other_member)

    client = Client()
    login_client(client, admin)
    listed = client.get("/api/sessions")
    assert listed.status_code == 200
    ids = {s["id"] for s in listed.json()["sessions"]}
    assert ids == {str(session_a.id), str(session_b.id)}
    assert str(session_other.id) not in ids
    assert client.get(f"/api/sessions/{session_a.id}").status_code == 200
    assert client.get(f"/api/sessions/{session_a.id}/messages").status_code == 200
    assert client.get(f"/api/sessions/{session_other.id}").status_code == 404


@pytest.mark.django_db(databases=["default", "session"])
def test_viewer_reads_all_tenant_sessions_but_cannot_write() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    viewer = create_user("viewer", tenant)
    outsider = create_user("member")
    session = create_session_row(member)
    other_tenant_session = create_session_row(outsider)

    client = Client()
    login_client(client, viewer)
    listed = client.get("/api/sessions")
    assert listed.status_code == 200
    assert [s["id"] for s in listed.json()["sessions"]] == [str(session.id)]
    assert client.get(f"/api/sessions/{session.id}").status_code == 200
    assert client.get(f"/api/sessions/{session.id}/messages").status_code == 200
    assert client.get(f"/api/sessions/{session.id}/artifacts").status_code == 200
    lineage = client.get("/api/sessions/lineage")
    assert lineage.status_code == 200
    assert [root["id"] for root in lineage.json()["roots"]] == [str(session.id)]
    assert client.get(f"/api/sessions/{other_tenant_session.id}").status_code == 404

    create_denied = post_json(client, "/api/sessions", {"stage": "molecule"})
    assert create_denied.status_code == 403
    message_denied = post_json(
        client, f"/api/sessions/{session.id}/messages", {"content": "只读用户不能发消息"}
    )
    assert message_denied.status_code == 403
    archive_denied = client.post(f"/api/sessions/{session.id}/archive")
    assert archive_denied.status_code == 403

    denials = AuditLogRow.objects.using("session").filter(
        action="permission.denied", actor_id=viewer.id
    )
    assert denials.count() == 3
    assert all(entry.detail["reason"] == "read_only_role" for entry in denials)

    logout = client.post("/api/auth/logout")
    assert logout.status_code == 204


@pytest.mark.django_db(databases=["default", "session"])
def test_admin_cannot_write_to_other_members_session_but_can_write_own() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    admin = create_user("admin", tenant)
    session = create_session_row(member)

    client = Client()
    login_client(client, admin)
    assert client.get(f"/api/sessions/{session.id}").status_code == 200
    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        message_denied = post_json(
            client, f"/api/sessions/{session.id}/messages", {"content": "越权"}
        )
    assert message_denied.status_code == 403
    assert gateway.return_value.start_run.call_count == 0
    assert client.post(f"/api/sessions/{session.id}/archive").status_code == 403
    assert client.post(f"/api/sessions/{session.id}/stop").status_code == 403
    review_denied = client.patch(
        f"/api/sessions/{session.id}/review-mode",
        data=json.dumps({"mode": "manual"}),
        content_type="application/json",
    )
    assert review_denied.status_code == 403

    entries = AuditLogRow.objects.using("session").filter(
        action="permission.denied", actor_id=admin.id
    )
    assert entries.count() == 3
    assert all(entry.detail["reason"] == "not_session_owner" for entry in entries)

    own_created = post_json(client, "/api/sessions", {"stage": "molecule"})
    assert own_created.status_code == 201
    own_id = own_created.json()["session"]["id"]
    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.start_run.return_value = "run-1"
        sent = post_json(
            client, f"/api/sessions/{own_id}/messages", {"content": "自己的会话"}
        )
    assert sent.status_code == 202
    assert client.post(f"/api/sessions/{own_id}/archive").status_code == 200


@pytest.mark.django_db(databases=["default", "session"])
def test_admin_can_inspect_tenant_audit_logs_and_member_is_denied() -> None:
    tenant = create_tenant()
    other_tenant = create_tenant()
    create_user("member", tenant, username="demo", password="demo1234")
    admin = create_user("admin", tenant, username="admin", password="admin1234")
    other_admin = create_user("admin", other_tenant)

    member_client = Client()
    login = post_json(
        member_client, "/api/auth/login", {"username": "demo", "password": "demo1234"}
    )
    assert login.status_code == 200
    session_id = post_json(member_client, "/api/sessions", {"stage": "molecule"}).json()[
        "session"
    ]["id"]
    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.start_run.return_value = "run-1"
        sent = post_json(
            member_client,
            f"/api/sessions/{session_id}/messages",
            {"content": "机密配方 LiPF6 1.2M"},
        )
        assert sent.status_code == 202
    archived = member_client.post(f"/api/sessions/{session_id}/archive")
    assert archived.status_code == 200

    denied = member_client.get("/api/admin/audit-logs")
    assert denied.status_code == 403
    assert denied.json()["code"] == "FORBIDDEN"
    assert member_client.post("/api/auth/logout").status_code == 204

    admin_client = Client()
    login_client(admin_client, admin)
    listed = admin_client.get("/api/admin/audit-logs")
    assert listed.status_code == 200
    entries = listed.json()["entries"]
    actions = {entry["action"] for entry in entries}
    assert {
        "auth.login",
        "session.created",
        "message.sent",
        "session.archived",
        "auth.logout",
        "permission.denied",
    } <= actions
    assert all(entry["tenant_id"] == str(tenant.id) for entry in entries)

    filtered = admin_client.get("/api/admin/audit-logs?action=session.archived")
    assert [e["action"] for e in filtered.json()["entries"]] == ["session.archived"]
    by_resource = admin_client.get(f"/api/admin/audit-logs?resource_id={session_id}")
    assert by_resource.status_code == 200
    assert all(e["resource_id"] == session_id for e in by_resource.json()["entries"])

    viewed = AuditLogRow.objects.using("session").filter(action="admin.audit_viewed")
    assert viewed.count() >= 2
    assert all(entry.actor_id == admin.id for entry in viewed)

    other_client = Client()
    login_client(other_client, other_admin)
    other_entries = other_client.get("/api/admin/audit-logs").json()["entries"]
    assert all(entry["tenant_id"] == str(other_tenant.id) for entry in other_entries)
    assert all(entry["action"] != "session.created" for entry in other_entries)


@pytest.mark.django_db(databases=["default", "session"])
def test_audit_redacts_credentials_and_business_payloads() -> None:
    tenant = create_tenant()
    create_user("member", tenant, username="demo", password="demo1234")
    admin = create_user("admin", tenant)

    member_client = Client()
    failed = post_json(
        member_client,
        "/api/auth/login",
        {"username": "demo", "password": "hunter2-secret"},
        REMOTE_ADDR="10.5.5.1",
    )
    assert failed.status_code == 401
    failure = AuditLogRow.objects.using("session").get(action="auth.login_failed")
    assert failure.detail["reason"] == "invalid_credentials"
    assert failure.detail["username"] == "d***"
    assert "hunter2-secret" not in json.dumps(failure.detail)

    login = post_json(
        member_client,
        "/api/auth/login",
        {"username": "demo", "password": "demo1234"},
        REMOTE_ADDR="10.5.5.2",
    )
    assert login.status_code == 200
    session_id = post_json(member_client, "/api/sessions", {"stage": "molecule"}).json()[
        "session"
    ]["id"]
    recipe = "机密配方 LiPF6 1.2M 高镍三元"
    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.start_run.return_value = "run-1"
        sent = post_json(
            member_client, f"/api/sessions/{session_id}/messages", {"content": recipe}
        )
        assert sent.status_code == 202

    message_entry = AuditLogRow.objects.using("session").get(action="message.sent")
    assert "content" not in message_entry.detail
    assert recipe not in json.dumps(message_entry.detail, ensure_ascii=False)
    assert message_entry.detail["seq"] == 1
    assert message_entry.resource_id is not None

    admin_client = Client()
    login_client(admin_client, admin)
    body = admin_client.get("/api/admin/audit-logs").content.decode()
    assert "hunter2-secret" not in body
    assert recipe not in body
    assert "demo1234" not in body


@pytest.mark.django_db(databases=["default", "session"])
def test_archive_session_blocks_further_messages() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    other_member = create_user("member", tenant)
    session = create_session_row(member)

    other_client = Client()
    login_client(other_client, other_member)
    assert other_client.post(f"/api/sessions/{session.id}/archive").status_code == 403

    client = Client()
    login_client(client, member)
    archived = client.post(f"/api/sessions/{session.id}/archive")
    assert archived.status_code == 200
    assert archived.json()["session"]["status"] == "archived"
    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.start_run.return_value = "run-1"
        blocked = post_json(
            client, f"/api/sessions/{session.id}/messages", {"content": "继续"}
        )
    assert blocked.status_code == 409
    assert AuditLogRow.objects.using("session").filter(action="session.archived").count() == 1


@pytest.mark.django_db(databases=["default", "session"])
def test_login_lockout_after_five_failures() -> None:
    tenant = create_tenant()
    user = create_user("member", tenant, username="demo", password="demo1234")
    client = Client()
    for index in range(5):
        response = post_json(
            client,
            "/api/auth/login",
            {"username": "demo", "password": "wrong"},
            REMOTE_ADDR=f"10.6.0.{index + 1}",
        )
        assert response.status_code == 401
    user.refresh_from_db(using="default")
    assert user.locked_until is not None
    locked = post_json(
        client,
        "/api/auth/login",
        {"username": "demo", "password": "demo1234"},
        REMOTE_ADDR="10.6.0.99",
    )
    assert locked.status_code == 401
    assert locked.json()["code"] == "UNAUTHENTICATED"
    assert locked.json()["message"] == "invalid username or password"
    assert (
        AuditLogRow.objects.using("session")
        .filter(action="auth.login_failed", detail__reason="account_locked")
        .count()
        == 1
    )
