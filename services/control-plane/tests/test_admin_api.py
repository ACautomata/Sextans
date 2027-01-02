from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import StringIO
from threading import Barrier
from uuid import uuid4

import pytest
from adapter.db.identity.models import AdminAccount as AdminAccountRow
from adapter.db.identity.models import AdminSetup as AdminSetupRow
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import (
    DjangoAdminAccountRepository,
    DjangoAdminSetupRepository,
    DjangoAuditRepository,
    DjangoPasswordHasher,
)
from application.admin_identity.use_case import AdminBootstrapService
from application.audit.model import UNKNOWN_TENANT_ID, AuditAction, AuditOutcome
from application.audit.use_case import AuditRecorder
from application.identity.model import ROLES, IdentityError, User
from django.contrib.auth.hashers import make_password
from django.core.management import call_command
from django.db import connections
from django.test import Client, override_settings

BOOTSTRAP_PASSWORD = "Sextans-Admin-Bootstrap-2026"
ADMIN_PASSWORD = "Sextans-Admin-Portrait-2026"


class TestAdminApi:
    def create_tenant(self, slug: str | None = None) -> TenantRow:
        return TenantRow.objects.using("default").create(
            name="演示租户", slug=slug or f"demo-{uuid4().hex[:8]}"
        )

    def create_user(
        self,
        role: str = "member",
        tenant: TenantRow | None = None,
        username: str | None = None,
        password: str | None = None,
    ) -> UserRow:
        tenant = tenant or self.create_tenant()
        return UserRow.objects.using("default").create(
            tenant=tenant,
            username=username or f"user-{uuid4().hex[:8]}",
            role=role,
            password_hash=make_password(password) if password else "not-a-real-hash",
        )

    def create_admin(self, username: str = "admin", password: str = ADMIN_PASSWORD):
        return AdminAccountRow.objects.using("default").create(
            username=username, password_hash=make_password(password)
        )

    def post_json(self, client: Client, url: str, payload: dict, **extra):
        return client.post(url, data=json.dumps(payload), content_type="application/json", **extra)

    def bootstrap_payload(self, token: str, **overrides) -> dict:
        return {
            "setup_token": token,
            "username": overrides.pop("username", f"admin-{uuid4().hex[:8]}"),
            "password": overrides.pop("password", BOOTSTRAP_PASSWORD),
            **overrides,
        }

    def setup_token(self) -> str:
        service = AdminBootstrapService(
            DjangoAdminAccountRepository(),
            DjangoAdminSetupRepository(),
            DjangoPasswordHasher(),
        )
        token = service.ensure_token(log=False)
        assert token is not None
        return token

    @pytest.mark.django_db(databases=["default", "session"])
    def test_bootstrap_status_reports_uninitialized_without_leaking_the_token(self) -> None:
        client = Client()
        response = client.get("/api/admin/bootstrap")
        assert response.status_code == 200
        assert response.json() == {"initialized": False}
        token = AdminSetupRow.objects.using("default").get(pk=1).setup_token
        assert isinstance(token, str) and len(token) >= 22
        assert token not in response.content.decode()
        assert response.cookies["csrftoken"].value

    @pytest.mark.django_db(databases=["default", "session"])
    def test_generated_setup_token_is_persisted_with_at_least_128_bits_and_shared(self) -> None:
        first = self.setup_token()
        second = self.setup_token()
        assert first == second
        assert len(first) >= 22  # token_urlsafe(32) carries 256 bits
        assert AdminSetupRow.objects.using("default").get(pk=1).setup_token == first

    @pytest.mark.django_db(databases=["default", "session"])
    def test_startup_command_prints_the_one_time_setup_token(self) -> None:
        stdout = StringIO()
        call_command("admin_setup_token", stdout=stdout)
        token = AdminSetupRow.objects.using("default").get(pk=1).setup_token
        assert token in stdout.getvalue()
        assert "已初始化" not in stdout.getvalue()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_bootstrap_rejects_missing_or_wrong_setup_token(self) -> None:
        token = self.setup_token()
        client = Client()
        wrong = self.post_json(
            client, "/api/admin/bootstrap", self.bootstrap_payload("wrong-token")
        )
        assert wrong.status_code == 403
        assert wrong.json()["code"] == "FORBIDDEN"
        missing = self.post_json(
            client,
            "/api/admin/bootstrap",
            {"username": "admin", "password": BOOTSTRAP_PASSWORD},
        )
        assert missing.status_code == 400
        assert AdminAccountRow.objects.using("default").count() == 0
        assert client.get("/api/admin/bootstrap").json() == {"initialized": False}
        assert token not in wrong.content.decode()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_bootstrap_creates_first_admin_and_closes_afterwards(self) -> None:
        token = self.setup_token()
        client = Client()
        payload = self.bootstrap_payload(token, username="first-admin")
        created = self.post_json(client, "/api/admin/bootstrap", payload)
        assert created.status_code == 201
        assert created.json()["admin"]["username"] == "first-admin"
        assert created.json()["admin"]["id"]
        assert "admin_sessionid" in created.cookies
        assert "sessionid" not in created.cookies

        admin = AdminAccountRow.objects.using("default").get(username="first-admin")
        assert created.json()["admin"]["id"] == str(admin.id)
        assert admin.password_hash != BOOTSTRAP_PASSWORD
        assert admin.password_hash.startswith("argon2$argon2id$")

        me = client.get("/api/admin/me")
        assert me.status_code == 200
        assert me.json()["admin"]["username"] == "first-admin"
        assert client.get("/api/admin/bootstrap").json() == {"initialized": True}

        second = self.post_json(
            Client(), "/api/admin/bootstrap", self.bootstrap_payload(token, username="second")
        )
        assert second.status_code == 409
        assert second.json()["code"] == "CONFLICT"
        assert second.json()["message"] == "administrator already initialized"
        assert AdminAccountRow.objects.using("default").count() == 1

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(ADMIN_SETUP_TOKEN="operator-supplied-setup-token-2026")
    def test_operator_supplied_setup_token_is_used_verbatim(self) -> None:
        client = Client()
        wrong = self.post_json(
            client,
            "/api/admin/bootstrap",
            self.bootstrap_payload("another-token-of-enough-length"),
        )
        assert wrong.status_code == 403
        assert AdminSetupRow.objects.using("default").get(pk=1).setup_token is None
        created = self.post_json(
            client,
            "/api/admin/bootstrap",
            self.bootstrap_payload("operator-supplied-setup-token-2026"),
        )
        assert created.status_code == 201

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(ADMIN_SETUP_TOKEN="short")
    def test_weak_operator_setup_token_is_reported_as_misconfigured(self) -> None:
        response = self.post_json(
            Client(), "/api/admin/bootstrap", self.bootstrap_payload("short")
        )
        assert response.status_code == 500
        assert response.json()["code"] == "INTERNAL"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_bootstrap_rejects_weak_password_without_creating_an_admin(self) -> None:
        token = self.setup_token()
        response = self.post_json(
            Client(),
            "/api/admin/bootstrap",
            self.bootstrap_payload(token, password="too-short"),
        )
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_INPUT"
        assert "15" in response.json()["message"]
        assert AdminAccountRow.objects.using("default").count() == 0
        assert not AdminSetupRow.objects.using("default").get(pk=1).locked_until

    @pytest.mark.django_db(databases=["default", "session"])
    def test_repeated_wrong_setup_tokens_lock_the_bootstrap_entry_point(self) -> None:
        token = self.setup_token()
        client = Client()
        for _ in range(5):
            denied = self.post_json(client, "/api/admin/bootstrap", self.bootstrap_payload("wrong"))
            assert denied.status_code == 403
        state = AdminSetupRow.objects.using("default").get(pk=1)
        assert state.failed_attempts == 5
        assert state.locked_until is not None
        locked = self.post_json(client, "/api/admin/bootstrap", self.bootstrap_payload(token))
        assert locked.status_code == 429
        assert locked.json()["code"] == "ACCOUNT_LOCKED"
        assert AdminAccountRow.objects.using("default").count() == 0

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_concurrent_bootstrap_requests_create_exactly_one_administrator(self) -> None:
        token = self.setup_token()
        barrier = Barrier(2)

        def submit(username: str) -> int:
            try:
                client = Client()
                barrier.wait(timeout=5)
                response = client.post(
                    "/api/admin/bootstrap",
                    data=json.dumps(self.bootstrap_payload(token, username=username)),
                    content_type="application/json",
                )
                return response.status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(submit, ["admin-a", "admin-b"]))

        assert sorted(statuses) == [201, 409]
        assert AdminAccountRow.objects.using("default").count() == 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_admin_login_logout_and_me_use_an_independent_session_cookie(self) -> None:
        self.create_admin("admin", ADMIN_PASSWORD)
        client = Client()
        assert client.get("/api/admin/me").json()["admin"] is None

        wrong = self.post_json(
            client, "/api/admin/login", {"username": "admin", "password": "wrong-password"}
        )
        assert wrong.status_code == 401
        assert wrong.json()["code"] == "UNAUTHENTICATED"

        login = self.post_json(
            client, "/api/admin/login", {"username": "ADMIN", "password": ADMIN_PASSWORD}
        )
        assert login.status_code == 200
        assert login.json()["admin"]["username"] == "admin"
        assert "admin_sessionid" in login.cookies
        assert login.cookies["admin_sessionid"].value
        assert "sessionid" not in login.cookies

        me = client.get("/api/admin/me")
        assert me.status_code == 200
        assert me.json()["admin"]["username"] == "admin"

        logout = client.post("/api/admin/logout")
        assert logout.status_code == 204
        assert client.get("/api/admin/me").json()["admin"] is None
        assert client.get("/api/admin/audit-logs").status_code == 401

    @pytest.mark.django_db(databases=["default", "session"])
    def test_admin_session_is_rejected_by_workbench_endpoints(self) -> None:
        tenant = self.create_tenant()
        self.create_user("member", tenant, username="demo", password="demo1234")
        self.create_admin("admin", ADMIN_PASSWORD)
        client = Client()
        assert client.get("/api/admin/me").json()["admin"] is None
        login = self.post_json(
            client, "/api/admin/login", {"username": "admin", "password": ADMIN_PASSWORD}
        )
        assert login.status_code == 200
        admin_key = login.cookies["admin_sessionid"].value

        assert client.get("/api/auth/me").json()["user"] is None
        assert client.get("/api/sessions").status_code == 401

        # Copying the admin session key into the workbench cookie still does not
        # grant a workbench identity: the payload carries no workbench user_id.
        copied = Client()
        copied.cookies["sessionid"] = admin_key
        assert copied.get("/api/auth/me").json()["user"] is None
        assert copied.get("/api/sessions").status_code == 401

        # An administrator account cannot log into the workbench.
        denied_login = self.post_json(
            Client(),
            "/api/auth/login",
            {"username": "admin", "password": ADMIN_PASSWORD},
        )
        assert denied_login.status_code == 401

    @pytest.mark.django_db(databases=["default", "session"])
    def test_workbench_session_is_rejected_by_admin_endpoints(self) -> None:
        tenant = self.create_tenant()
        self.create_user("member", tenant, username="demo", password="demo1234")
        self.create_admin("admin", ADMIN_PASSWORD)
        member = Client()
        login = self.post_json(
            member, "/api/auth/login", {"username": "demo", "password": "demo1234"}
        )
        assert login.status_code == 200
        member_key = login.cookies["sessionid"].value

        assert member.get("/api/admin/me").json()["admin"] is None
        assert member.get("/api/admin/audit-logs").status_code == 401
        assert member.post("/api/admin/logout").status_code == 401

        copied = Client()
        copied.cookies["admin_sessionid"] = member_key
        assert copied.get("/api/admin/me").json()["admin"] is None
        assert copied.get("/api/admin/audit-logs").status_code == 401

        # A workbench user cannot log into the admin portal.
        denied = self.post_json(
            Client(), "/api/admin/login", {"username": "demo", "password": "demo1234"}
        )
        assert denied.status_code == 401

    @pytest.mark.django_db(databases=["default", "session"])
    def test_audit_logs_require_admin_session_and_support_filters(self) -> None:
        tenant = self.create_tenant()
        self.create_user("member", tenant, username="demo", password="demo1234")
        admin = self.create_admin("admin", ADMIN_PASSWORD)
        client = Client()
        self.post_json(
            client, "/api/admin/login", {"username": "admin", "password": ADMIN_PASSWORD}
        )
        listed = client.get("/api/admin/audit-logs")
        assert listed.status_code == 200
        actions = {entry["action"] for entry in listed.json()["entries"]}
        assert "auth.login" in actions
        assert listed.json()["entries"][0]["actor_id"] == str(admin.id)
        invalid = client.get("/api/admin/audit-logs?outcome=unknown")
        assert invalid.status_code == 400
        assert invalid.json()["code"] == "INVALID_INPUT"

    def seed_audit_entries(self, admin: AdminAccountRow) -> list:
        recorder = AuditRecorder(DjangoAuditRepository())
        base = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
        return [
            recorder.record(
                tenant_id=UNKNOWN_TENANT_ID,
                actor_id=admin.id,
                action=action,
                outcome=outcome,
                resource_type="session",
                resource_id=uuid4(),
                now=base + timedelta(hours=index),
            )
            for index, (action, outcome) in enumerate(
                (
                    (AuditAction.LOGIN, AuditOutcome.SUCCESS),
                    (AuditAction.SESSION_CREATED, AuditOutcome.DENIED),
                    (AuditAction.LOGOUT, AuditOutcome.SUCCESS),
                )
            )
        ]

    @pytest.mark.django_db(databases=["default", "session"])
    def test_audit_logs_filter_by_time_range_and_other_filters(self) -> None:
        admin = self.create_admin("admin", ADMIN_PASSWORD)
        entries = self.seed_audit_entries(admin)
        client = Client()
        self.post_json(
            client, "/api/admin/login", {"username": "admin", "password": ADMIN_PASSWORD}
        )

        windowed = client.get(
            "/api/admin/audit-logs?from=2026-05-01T13:00:00Z&to=2026-05-01T14:00:00Z"
        )
        assert windowed.status_code == 200
        assert [entry["id"] for entry in windowed.json()["entries"]] == [
            str(entries[2].id),
            str(entries[1].id),
        ]

        filtered = client.get(
            "/api/admin/audit-logs"
            "?action=session.created&from=2026-05-01T00:00:00Z&to=2026-05-02T00:00:00Z"
        )
        assert [entry["id"] for entry in filtered.json()["entries"]] == [str(entries[1].id)]

        denied = client.get(
            "/api/admin/audit-logs?action=session.created&outcome=denied"
            "&from=2026-05-01T00:00:00Z&to=2026-05-02T00:00:00Z"
        )
        assert [entry["id"] for entry in denied.json()["entries"]] == [str(entries[1].id)]

        invalid_time = client.get("/api/admin/audit-logs?from=not-a-timestamp")
        assert invalid_time.status_code == 400
        assert invalid_time.json()["code"] == "INVALID_INPUT"

        reversed_range = client.get(
            "/api/admin/audit-logs?from=2026-05-02T00:00:00Z&to=2026-05-01T00:00:00Z"
        )
        assert reversed_range.status_code == 400
        assert reversed_range.json()["code"] == "INVALID_INPUT"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_audit_logs_paginate_with_limit_and_offset(self) -> None:
        admin = self.create_admin("admin", ADMIN_PASSWORD)
        recorder = AuditRecorder(DjangoAuditRepository())
        base = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
        created = [
            recorder.record(
                tenant_id=UNKNOWN_TENANT_ID,
                actor_id=admin.id,
                action=AuditAction.MESSAGE_SENT,
                now=base + timedelta(minutes=index),
            )
            for index in range(3)
        ]
        client = Client()
        self.post_json(
            client, "/api/admin/login", {"username": "admin", "password": ADMIN_PASSWORD}
        )

        first = client.get("/api/admin/audit-logs?action=message.sent&limit=2&offset=0")
        assert first.status_code == 200
        assert [entry["id"] for entry in first.json()["entries"]] == [
            str(created[2].id),
            str(created[1].id),
        ]

        second = client.get("/api/admin/audit-logs?action=message.sent&limit=2&offset=2")
        assert [entry["id"] for entry in second.json()["entries"]] == [str(created[0].id)]

        beyond = client.get("/api/admin/audit-logs?action=message.sent&limit=2&offset=4")
        assert beyond.status_code == 200
        assert beyond.json()["entries"] == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_login_failures_lock_the_admin_account_after_five_attempts(self) -> None:
        self.create_admin("admin", ADMIN_PASSWORD)
        client = Client()
        for _ in range(5):
            response = self.post_json(
                client,
                "/api/admin/login",
                {"username": "admin", "password": "wrong-password"},
                REMOTE_ADDR="10.9.9.9",
            )
            assert response.status_code == 401
        admin = AdminAccountRow.objects.using("default").get(username="admin")
        assert admin.locked_until is not None
        assert admin.locked_until > datetime.now(UTC)
        locked = self.post_json(
            client,
            "/api/admin/login",
            {"username": "admin", "password": ADMIN_PASSWORD},
            REMOTE_ADDR="10.9.9.10",
        )
        assert locked.status_code == 401

    def test_workbench_roles_are_reduced_to_member_and_viewer(self) -> None:
        assert ROLES == ("member", "viewer")
        with pytest.raises(IdentityError):
            User(id=uuid4(), tenant_id=uuid4(), username="admin", role="admin")


class TestAdminAccountProvisioning:
    @pytest.mark.django_db(databases=["default", "session"])
    def test_admin_setup_token_command_reports_closed_after_an_admin_exists(self) -> None:
        AdminAccountRow.objects.using("default").create(
            username="admin", password_hash=make_password(ADMIN_PASSWORD)
        )
        stdout = StringIO()
        call_command("admin_setup_token", stdout=stdout)
        assert "已经" in stdout.getvalue() or "initialized" in stdout.getvalue()
        assert AdminSetupRow.objects.using("default").filter(pk=1).exists() is False

    @pytest.mark.django_db(databases=["default", "session"])
    def test_components_share_the_admin_password_baseline(self) -> None:
        hasher = DjangoPasswordHasher()
        encoded = hasher.hash("Valid-passphrase-2026")
        assert encoded.startswith("argon2$argon2id$")
        assert hasher.verify("Valid-passphrase-2026", encoded)
