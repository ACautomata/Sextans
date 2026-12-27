from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from datetime import UTC, datetime
from types import ModuleType
from unittest.mock import patch
from uuid import uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import AuditLog as AuditLogRow
from adapter.web.middleware import (
    ExceptionLoggingMiddleware,
    RateLimitMiddleware,
    RequestIDMiddleware,
    ResponseBufferingMiddleware,
    SessionAuthMiddleware,
    TenantMiddleware,
)
from application.identity.model import User
from application.session.model import DEFAULT_RUN_LEASE_SECONDS, Session
from config.settings import ProxySSLConfig, RateLimitConfig, TrustedProxyConfig
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.http import HttpResponse, StreamingHttpResponse
from django.test import Client, RequestFactory, override_settings
from sextans.common import LogContext
from sextans.contracts import SSEEvent, SSEEventType


class RateLimitDecision:
    """Allowed decision object returned by the recording limiter."""

    def __init__(self, allowed: bool = True, retry_after: int = 0) -> None:
        self.allowed = allowed
        self.retry_after = retry_after


class RecordingLimiter:
    """Rate limiter double that records hits and can reject them with a message."""

    def __init__(self, calls: list[str], *, rejection: str | None = None) -> None:
        self._calls = calls
        self._rejection = rejection

    def hit(self, rule, key):
        self._calls.append(rule.name)
        if self._rejection is not None:
            raise AssertionError(self._rejection)
        return RateLimitDecision()


class TestMiddleware:
    def create_user(self, role: str = "member") -> User:
        tenant = TenantRow.objects.using("default").create(
            name="demo", slug=f"demo-{uuid4().hex[:8]}"
        )
        row = UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"user-{uuid4().hex[:8]}",
            role=role,
            password_hash="not-a-real-hash",
        )
        return User(id=row.id, tenant_id=tenant.id, username=row.username, role=row.role)

    def login_client(self, client: Client, user: User) -> None:
        session = client.session
        session["user_id"] = str(user.id)
        session.save()

    def test_middleware_layers_follow_spec_order(self) -> None:
        chain = settings.MIDDLEWARE
        layers = [
            "adapter.web.middleware.RequestIDMiddleware",
            "adapter.web.middleware.TenantMiddleware",
            "adapter.web.middleware.SessionAuthMiddleware",
            "adapter.web.middleware.AuthorizationMiddleware",
            "adapter.web.middleware.AuditMiddleware",
            "adapter.web.middleware.RateLimitMiddleware",
            "django.middleware.security.SecurityMiddleware",
            "django.middleware.common.CommonMiddleware",
            "django.middleware.csrf.CsrfViewMiddleware",
            "adapter.web.middleware.ExceptionLoggingMiddleware",
        ]
        positions = [chain.index(layer) for layer in layers]
        assert positions == sorted(positions)
        assert chain.index("django.contrib.sessions.middleware.SessionMiddleware") < chain.index(
            "adapter.web.middleware.SessionAuthMiddleware"
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_request_id_is_propagated_and_generated(self) -> None:
        client = Client()
        response = client.get("/healthz", HTTP_X_REQUEST_ID="req-abc")
        assert response["X-Request-ID"] == "req-abc"
        generated = client.get("/healthz")
        assert generated["X-Request-ID"]
        assert generated["X-Request-ID"] != "req-abc"

    def test_tenant_middleware_parses_requested_tenant_without_trusting_it(self) -> None:
        factory = RequestFactory()
        captured = {}

        def get_response(request):
            captured["requested_tenant_id"] = request.requested_tenant_id
            captured["tenant_id"] = getattr(request, "tenant_id", None)
            captured["log_tenant_id"] = LogContext.snapshot()["tenant_id"]
            return HttpResponse("ok")

        middleware = TenantMiddleware(get_response)
        tenant_id = uuid4()
        request = factory.get("/api/sessions", HTTP_X_TENANT_ID=str(tenant_id))
        assert middleware(request).status_code == 200
        assert captured == {
            "requested_tenant_id": tenant_id,
            "tenant_id": None,
            "log_tenant_id": None,
        }

        bad = middleware(factory.get("/api/sessions", HTTP_X_TENANT_ID="not-a-uuid"))
        assert bad.status_code == 400
        assert json.loads(bad.content)["code"] == "INVALID_INPUT"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_session_auth_middleware_is_single_owner_of_tenant_context(self) -> None:
        user = self.create_user()
        factory = RequestFactory()

        def run(header_value: str | None, *, authenticated: bool):
            captured = {}

            def get_response(request):
                captured["tenant_id"] = request.tenant_id
                captured["log_tenant_id"] = LogContext.snapshot()["tenant_id"]
                return HttpResponse("ok")

            request = factory.get("/api/sessions")
            request.requested_tenant_id = header_value
            request.session = {"user_id": str(user.id)} if authenticated else {}
            SessionAuthMiddleware(get_response)(request)
            return captured

        assert run(None, authenticated=True) == {
            "tenant_id": user.tenant_id,
            "log_tenant_id": str(user.tenant_id),
        }
        assert run(str(uuid4()), authenticated=False) == {
            "tenant_id": None,
            "log_tenant_id": None,
        }

    def test_illegal_request_id_header_is_replaced(self) -> None:
        client = Client()
        forged = "bad id<script>"
        response = client.get("/healthz", HTTP_X_REQUEST_ID=forged)
        assert response["X-Request-ID"] != forged
        assert response["X-Request-ID"]
        too_long = "a" * 200
        response = client.get("/healthz", HTTP_X_REQUEST_ID=too_long)
        assert response["X-Request-ID"] != too_long
        assert len(response["X-Request-ID"]) <= 128

    def test_illegal_request_id_is_not_bound_to_log_context(self) -> None:
        factory = RequestFactory()
        captured = {}

        def get_response(request):
            captured.update(LogContext.snapshot())
            return HttpResponse("ok")

        response = RequestIDMiddleware(get_response)(
            factory.get("/healthz", HTTP_X_REQUEST_ID="forged id<script>")
        )
        assert captured["request_id"] == response["X-Request-ID"]
        assert captured["request_id"] != "forged id<script>"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_tenant_mismatch_is_rejected_and_audited(self) -> None:
        user = self.create_user()
        client = Client()
        self.login_client(client, user)
        response = client.get("/api/sessions", HTTP_X_TENANT_ID=str(uuid4()))
        assert response.status_code == 403
        entry = AuditLogRow.objects.using("session").filter(action="permission.denied").first()
        assert entry is not None
        assert entry.actor_id == user.id
        assert entry.detail["reason"] == "tenant_mismatch"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_unknown_api_path_returns_json_not_found_envelope(self) -> None:
        client = Client()
        for path in ("/api/does-not-exist", "/api/sessions/not-a-uuid", "/api"):
            response = client.get(path, HTTP_X_REQUEST_ID="req-404")
            assert response.status_code == 404
            assert response["Content-Type"].startswith("application/json")
            assert response.json() == {
                "code": "NOT_FOUND",
                "message": "resource not found",
                "request_id": "req-404",
            }
            assert response["X-Request-ID"] == "req-404"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_unauthenticated_protected_endpoint_returns_401(self) -> None:
        response = Client().get("/api/sessions")
        assert response.status_code == 401
        assert response.json()["code"] == "UNAUTHENTICATED"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_viewer_write_is_denied_by_authorization_layer_and_audited(self) -> None:
        viewer = self.create_user(role="viewer")
        client = Client()
        self.login_client(client, viewer)
        response = client.post(
            "/api/sessions",
            data=json.dumps({}),
            content_type="application/json",
            HTTP_USER_AGENT="pytest-agent",
            REMOTE_ADDR="10.1.2.3",
            HTTP_X_REQUEST_ID="req-deny",
        )
        assert response.status_code == 403
        assert response.json()["code"] == "FORBIDDEN"
        entry = AuditLogRow.objects.using("session").get(action="permission.denied")
        assert entry.actor_id == viewer.id
        assert entry.outcome == "denied"
        assert entry.request_id == "req-deny"
        assert entry.ip == "10.1.2.3"
        assert entry.user_agent == "pytest-agent"
        assert entry.detail["reason"] == "read_only_role"
        assert entry.detail["role"] == "viewer"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_audit_middleware_flushes_login_with_request_metadata(self) -> None:
        tenant = TenantRow.objects.using("default").create(
            name="demo", slug=f"demo-{uuid4().hex[:8]}"
        )
        user = UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"user-{uuid4().hex[:8]}",
            role="member",
            password_hash=make_password("secret-pass-123"),
        )
        client = Client()
        response = client.post(
            "/api/auth/login",
            data=json.dumps({"username": user.username, "password": "secret-pass-123"}),
            content_type="application/json",
            HTTP_USER_AGENT="pytest-agent",
            REMOTE_ADDR="10.9.8.7",
            HTTP_X_REQUEST_ID="req-login",
        )
        assert response.status_code == 200
        entry = AuditLogRow.objects.using("session").get(action="auth.login")
        assert entry.actor_id == user.id
        assert entry.request_id == "req-login"
        assert entry.ip == "10.9.8.7"
        assert entry.user_agent == "pytest-agent"
        assert entry.detail == {"method": "local"}

    @pytest.mark.django_db(databases=["default", "session"])
    def test_exception_response_never_leaks_stack_trace(self) -> None:
        user = self.create_user()
        client = Client(raise_request_exception=False)
        self.login_client(client, user)
        with patch(
            "adapter.web.views.ListSessions.execute", side_effect=RuntimeError("secret-boom")
        ):
            response = client.get("/api/sessions", HTTP_X_REQUEST_ID="req-err")
        assert response.status_code == 500
        body = response.content.decode()
        assert "Traceback" not in body
        assert "secret-boom" not in body
        assert "RuntimeError" not in body
        payload = json.loads(body)
        assert payload == {
            "code": "INTERNAL",
            "message": "internal server error",
            "request_id": "req-err",
        }
        assert response["X-Request-ID"] == "req-err"

    def test_exception_logging_middleware_handles_direct_exception(self) -> None:
        factory = RequestFactory()
        request = factory.get("/boom")
        request.request_id = "req-direct"

        def get_response(_request):
            raise ValueError("kaboom")

        response = ExceptionLoggingMiddleware(get_response)(request)
        assert response.status_code == 500
        assert b"kaboom" not in response.content
        assert b"Traceback" not in response.content

    def test_response_buffering_middleware_skips_streaming_responses(self) -> None:
        factory = RequestFactory()
        stream = StreamingHttpResponse(iter(["data: x\n\n"]), content_type="text/event-stream")
        middleware = ResponseBufferingMiddleware(lambda _request: stream)
        result = middleware(factory.get("/api/sessions/x/events"))
        assert result is stream
        assert result.streaming is True

        plain = HttpResponse("hello")
        result_plain = ResponseBufferingMiddleware(lambda _request: plain)(factory.get("/healthz"))
        assert result_plain is plain
        assert result_plain.content == b"hello"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_sse_endpoint_skips_buffering_and_sets_no_accel_buffering(self) -> None:
        user = self.create_user()
        session = Session.create(
            tenant_id=user.tenant_id,
            user_id=user.id,
            title="sse",
            now=datetime.now(UTC),
        )
        DjangoSessionRepository().add(session)
        client = Client()
        self.login_client(client, user)

        event = SSEEvent(
            id="1-0",
            type=SSEEventType.MESSAGE_DELTA,
            session_id=str(session.id),
            data={"text": "hi"},
            created_at=datetime.now(UTC),
        )

        async def fake_stream(_session_id, _after_id, _block_ms):
            yield "1-0", event

        with patch(
            "adapter.web.views.RedisEventStreamReader.read_after", side_effect=fake_stream
        ):
            response = client.get(f"/api/sessions/{session.id}/events")

        assert response.status_code == 200
        assert response["X-Accel-Buffering"] == "no"
        assert response["Cache-Control"] == "no-cache"
        assert response.streaming is True
        async def collect():
            chunks = []
            async for chunk in response.streaming_content:
                chunks.append(chunk)
            return b"".join(chunks).decode()

        body = asyncio.run(collect())
        assert "data: " in body
        assert "message.delta" in body

    @pytest.mark.django_db(databases=["default", "session"])
    def test_authorization_runs_before_rate_limit_for_forbidden_writes(self) -> None:
        viewer = self.create_user(role="viewer")
        client = Client()
        self.login_client(client, viewer)
        calls: list[str] = []

        limiter = RecordingLimiter(
            calls, rejection="rate limiter must not run for forbidden requests"
        )

        with patch.object(RateLimitMiddleware, "_get_limiter", return_value=limiter):
            response = client.post(
                "/api/sessions",
                data=json.dumps({}),
                content_type="application/json",
            )
        assert response.status_code == 403
        assert response.json()["code"] == "FORBIDDEN"
        assert calls == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_authorization_runs_before_rate_limit_for_unauthenticated_requests(self) -> None:
        calls: list[str] = []

        limiter = RecordingLimiter(
            calls, rejection="rate limiter must not run for unauthenticated requests"
        )

        with patch.object(RateLimitMiddleware, "_get_limiter", return_value=limiter):
            response = Client().get("/api/sessions")
        assert response.status_code == 401
        assert calls == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_authorized_request_still_reaches_rate_limit_and_view(self) -> None:
        member = self.create_user(role="member")
        client = Client()
        self.login_client(client, member)
        calls: list[str] = []

        limiter = RecordingLimiter(calls)

        with patch.object(RateLimitMiddleware, "_get_limiter", return_value=limiter):
            response = client.post(
                "/api/sessions",
                data=json.dumps({}),
                content_type="application/json",
            )
        assert response.status_code == 201
        assert calls == ["write"]

    def test_proxy_ssl_header_is_driven_by_environment(self) -> None:
        assert ProxySSLConfig.from_env({}) is None
        assert ProxySSLConfig.from_env({"SECURE_PROXY_SSL_HEADER": "  "}) is None
        assert ProxySSLConfig.from_env({"SECURE_PROXY_SSL_HEADER": "X-Forwarded-Proto:https"}) == (
            "HTTP_X_FORWARDED_PROTO",
            "https",
        )
        with pytest.raises(RuntimeError):
            ProxySSLConfig.from_env({"SECURE_PROXY_SSL_HEADER": "X-Forwarded-Proto"})

    def test_x_forwarded_proto_https_is_recognized_when_proxy_header_enabled(self) -> None:
        header = ProxySSLConfig.from_env({"SECURE_PROXY_SSL_HEADER": "X-Forwarded-Proto:https"})
        factory = RequestFactory()
        with override_settings(SECURE_PROXY_SSL_HEADER=header):
            assert factory.get("/healthz", HTTP_X_FORWARDED_PROTO="https").is_secure() is True
            assert factory.get("/healthz", HTTP_X_FORWARDED_PROTO="http").is_secure() is False

    def post_failed_login(self, client: Client, *, remote_addr: str, **headers: str):
        return client.post(
            "/api/auth/login",
            data=json.dumps({"username": "nobody", "password": "wrong"}),
            content_type="application/json",
            REMOTE_ADDR=remote_addr,
            **headers,
        )

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(TRUSTED_PROXY_CONFIG=TrustedProxyConfig())
    def test_untrusted_forwarded_for_is_ignored_for_audit_ip(self) -> None:
        response = self.post_failed_login(
            Client(),
            remote_addr="10.9.8.7",
            HTTP_X_FORWARDED_FOR="203.0.113.9",
            HTTP_X_REAL_IP="203.0.113.10",
        )
        assert response.status_code == 401
        entry = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert entry.ip == "10.9.8.7"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_trusted_proxy_forwarded_for_sets_audit_ip(self) -> None:
        with override_settings(TRUSTED_PROXY_CONFIG=TrustedProxyConfig(("10.9.0.0/16",))):
            response = self.post_failed_login(
                Client(),
                remote_addr="10.9.0.5",
                HTTP_X_FORWARDED_FOR="203.0.113.9",
                HTTP_X_REAL_IP="203.0.113.9",
            )
        assert response.status_code == 401
        entry = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert entry.ip == "203.0.113.9"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_trusted_proxy_ignores_forged_left_forwarded_hops(self) -> None:
        with override_settings(TRUSTED_PROXY_CONFIG=TrustedProxyConfig(("10.9.0.0/16",))):
            response = self.post_failed_login(
                Client(),
                remote_addr="10.9.0.5",
                HTTP_X_FORWARDED_FOR="198.51.100.1, 203.0.113.9",
                HTTP_X_REAL_IP="203.0.113.9",
            )
        assert response.status_code == 401
        entry = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert entry.ip == "203.0.113.9"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_trusted_proxy_uses_real_ip_header_when_forwarded_for_is_absent(self) -> None:
        with override_settings(TRUSTED_PROXY_CONFIG=TrustedProxyConfig(("10.9.0.0/16",))):
            response = self.post_failed_login(
                Client(),
                remote_addr="10.9.0.5",
                HTTP_X_REAL_IP="203.0.113.11",
            )
        assert response.status_code == 401
        entry = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert entry.ip == "203.0.113.11"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_external_lb_chain_sets_audit_ip_from_verified_client_hop(self) -> None:
        config = TrustedProxyConfig(("172.28.0.2/32", "10.8.0.10/32"))
        with override_settings(TRUSTED_PROXY_CONFIG=config):
            response = self.post_failed_login(
                Client(),
                remote_addr="172.28.0.2",
                HTTP_X_FORWARDED_FOR="198.51.100.1, 203.0.113.9, 10.8.0.10",
            )
        assert response.status_code == 401
        entry = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert entry.ip == "203.0.113.9"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_untrusted_intermediate_proxy_hop_is_used_instead_of_forged_left_hop(self) -> None:
        config = TrustedProxyConfig(("172.28.0.2/32", "10.8.0.10/32"))
        with override_settings(TRUSTED_PROXY_CONFIG=config):
            response = self.post_failed_login(
                Client(),
                remote_addr="172.28.0.2",
                HTTP_X_FORWARDED_FOR="203.0.113.9, 198.51.100.7, 10.8.0.10",
            )
        assert response.status_code == 401
        entry = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert entry.ip == "198.51.100.7"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_business_container_on_compose_subnet_cannot_forge_audit_ip(self) -> None:
        with override_settings(TRUSTED_PROXY_CONFIG=TrustedProxyConfig(("172.28.0.2/32",))):
            response = self.post_failed_login(
                Client(),
                remote_addr="172.28.0.5",
                HTTP_X_FORWARDED_FOR="203.0.113.9",
                HTTP_X_REAL_IP="203.0.113.9",
            )
        assert response.status_code == 401
        entry = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert entry.ip == "172.28.0.5"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_ipv4_mapped_ipv6_client_is_normalized_in_audit_ip(self) -> None:
        with override_settings(TRUSTED_PROXY_CONFIG=TrustedProxyConfig(("172.28.0.2/32",))):
            response = self.post_failed_login(
                Client(),
                remote_addr="::ffff:172.28.0.2",
                HTTP_X_FORWARDED_FOR="::ffff:203.0.113.9",
            )
        assert response.status_code == 401
        entry = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert entry.ip == "203.0.113.9"

    def test_trusted_proxy_config_is_driven_by_environment(self) -> None:
        assert TrustedProxyConfig.from_env({}).cidrs == ()
        assert TrustedProxyConfig.from_env({"TRUSTED_PROXY_CIDRS": "  "}).cidrs == ()
        assert TrustedProxyConfig.from_env(
            {"TRUSTED_PROXY_CIDRS": "10.0.0.0/8, ::1/128"}
        ).cidrs == ("10.0.0.0/8", "::1/128")
        with pytest.raises(RuntimeError):
            TrustedProxyConfig.from_env({"TRUSTED_PROXY_CIDRS": "not-a-cidr"})

    def test_trusted_proxy_config_parses_once_and_resolves_headers(self, monkeypatch) -> None:
        config = TrustedProxyConfig.from_env({"TRUSTED_PROXY_CIDRS": "10.9.0.0/16, ::1/128"})
        assert config.is_trusted_proxy("10.9.1.2") is True
        assert config.is_trusted_proxy("11.0.0.1") is False
        assert config.is_trusted_proxy("::1") is True
        assert config.is_trusted_proxy("not-an-ip") is False
        assert (
            config.resolve_client_ip("203.0.113.5", "198.51.100.1", "203.0.113.9")
            == "203.0.113.5"
        )
        assert (
            config.resolve_client_ip("10.9.0.5", "198.51.100.1, 203.0.113.9", "203.0.113.9")
            == "203.0.113.9"
        )
        assert config.resolve_client_ip("10.9.0.5", "", "203.0.113.11") == "203.0.113.11"
        assert config.resolve_client_ip("10.9.0.5", "", "") == "10.9.0.5"
        assert config.resolve_client_ip("::1", "203.0.113.12", None) == "203.0.113.12"

        def fail_if_reparsed(_cidr, **_kwargs):
            raise AssertionError("CIDR networks must be parsed once, not per request")

        monkeypatch.setattr("config.settings.ipaddress.ip_network", fail_if_reparsed)
        assert (
            config.resolve_client_ip("10.9.0.5", "198.51.100.1, 203.0.113.9", "203.0.113.9")
            == "203.0.113.9"
        )

    def test_single_nginx_topology_resolves_client_behind_bundled_proxy(self) -> None:
        config = TrustedProxyConfig(("172.28.0.2/32",))
        assert config.resolve_client_ip("172.28.0.2", "203.0.113.9") == "203.0.113.9"
        assert (
            config.resolve_client_ip("172.28.0.2", "198.51.100.1, 203.0.113.9")
            == "203.0.113.9"
        )

    def test_external_lb_topology_walks_trusted_hops_right_to_left(self) -> None:
        config = TrustedProxyConfig(("172.28.0.2/32", "10.8.0.10/32"))
        assert (
            config.resolve_client_ip("172.28.0.2", "203.0.113.9, 10.8.0.10")
            == "203.0.113.9"
        )
        assert (
            config.resolve_client_ip("172.28.0.2", "198.51.100.1, 203.0.113.9, 10.8.0.10")
            == "203.0.113.9"
        )

    def test_untrusted_intermediate_hop_is_not_bypassed(self) -> None:
        config = TrustedProxyConfig(("172.28.0.2/32", "10.8.0.10/32"))
        assert config.resolve_client_ip("172.28.0.2", "203.0.113.9, 198.51.100.7") == "198.51.100.7"
        assert (
            config.resolve_client_ip("172.28.0.2", "203.0.113.9, 198.51.100.7, 10.8.0.10")
            == "198.51.100.7"
        )

    def test_forwarded_chain_returns_leftmost_hop_when_every_hop_is_trusted(self) -> None:
        config = TrustedProxyConfig(("172.28.0.2/32", "10.8.0.10/32"))
        assert config.resolve_client_ip("172.28.0.2", "10.8.0.10") == "10.8.0.10"

    def test_invalid_forwarded_hop_stops_chain_at_last_trusted_proxy(self) -> None:
        config = TrustedProxyConfig(("172.28.0.2/32", "10.8.0.10/32"))
        assert config.resolve_client_ip("172.28.0.2", "203.0.113.9, not-an-ip") == "172.28.0.2"
        assert (
            config.resolve_client_ip("172.28.0.2", "not-an-ip, 10.8.0.10") == "10.8.0.10"
        )

    def test_ipv4_mapped_ipv6_is_normalized_to_ipv4(self) -> None:
        config = TrustedProxyConfig(("172.28.0.2/32",))
        assert TrustedProxyConfig.normalize_ip("::ffff:203.0.113.9") == "203.0.113.9"
        assert TrustedProxyConfig.normalize_ip("::FFFF:203.0.113.9") == "203.0.113.9"
        assert TrustedProxyConfig.normalize_ip("2001:db8::1") == "2001:db8::1"
        assert config.is_trusted_proxy("::ffff:172.28.0.2") is True
        assert config.resolve_client_ip("::ffff:172.28.0.2", "::ffff:203.0.113.9") == "203.0.113.9"
        assert (
            TrustedProxyConfig(("172.28.0.2/32", "10.8.0.10/32")).resolve_client_ip(
                "172.28.0.2", "203.0.113.9, ::ffff:10.8.0.10"
            )
            == "203.0.113.9"
        )
        assert (
            config.resolve_client_ip("::ffff:203.0.113.9", "198.51.100.1") == "203.0.113.9"
        )

    def test_default_run_lease_exceeds_default_runtime_timeout(self) -> None:
        defaults = self.deployment_settings()
        assert DEFAULT_RUN_LEASE_SECONDS == 600
        assert defaults.RUN_TIMEOUT_SECONDS == 300
        assert defaults.SESSION_RUN_LEASE_SECONDS > defaults.RUN_TIMEOUT_SECONDS

    def test_custom_run_timeout_can_be_fractional(self) -> None:
        configured = self.deployment_settings(
            SESSION_RUN_LEASE_SECONDS="751", RUN_TIMEOUT_SECONDS="750.5"
        )
        assert configured.SESSION_RUN_LEASE_SECONDS == 751
        assert configured.RUN_TIMEOUT_SECONDS == 750.5

    @pytest.mark.parametrize(
        "overrides", [{"RUN_TIMEOUT_SECONDS": "700"}, {"SESSION_RUN_LEASE_SECONDS": "300"}]
    )
    def test_single_override_must_be_safe_with_other_default(self, overrides: dict) -> None:
        with pytest.raises(RuntimeError, match="SESSION_RUN_LEASE_SECONDS > RUN_TIMEOUT_SECONDS"):
            self.deployment_settings(**overrides)

    @pytest.mark.parametrize(
        ("lease", "timeout"),
        [
            ("750", "750"),
            ("750", "750.5"),
            ("", "300"),
            ("long", "300"),
            ("0", "300"),
            ("-1", "300"),
            ("600.5", "300"),
            ("600", ""),
            ("600", "bad"),
            ("600", "0"),
            ("600", "-1"),
            ("600", "nan"),
            ("600", "inf"),
            ("600", "-inf"),
        ],
    )
    def test_unsafe_run_lease_prevents_startup(self, lease: str, timeout: str) -> None:
        with pytest.raises(RuntimeError) as error:
            self.deployment_settings(SESSION_RUN_LEASE_SECONDS=lease, RUN_TIMEOUT_SECONDS=timeout)
        message = str(error.value)
        assert "SESSION_RUN_LEASE_SECONDS > RUN_TIMEOUT_SECONDS" in message
        assert f"SESSION_RUN_LEASE_SECONDS={lease}" in message
        assert f"RUN_TIMEOUT_SECONDS={timeout}" in message

    def test_rate_limit_config_is_driven_by_environment(self) -> None:
        default = (10, 60)
        assert RateLimitConfig.from_env({}, "RATE_LIMIT_WRITE", default) == default
        assert RateLimitConfig.from_env(
            {"RATE_LIMIT_WRITE": "  "}, "RATE_LIMIT_WRITE", default
        ) == default
        assert (
            RateLimitConfig.from_env({"RATE_LIMIT_WRITE": "60,30"}, "RATE_LIMIT_WRITE", default)
            == (60, 30)
        )
        assert RateLimitConfig.from_env(
            {"RATE_LIMIT_WRITE": " 30 , 120 "}, "RATE_LIMIT_WRITE", default
        ) == (30, 120)
        for invalid in ("60", "60,", ",60", "60,60,60", "a,60", "60,b", "0,60", "60,0", "-1,60"):
            with pytest.raises(RuntimeError):
                RateLimitConfig.from_env({"RATE_LIMIT_WRITE": invalid}, "RATE_LIMIT_WRITE", default)

    def deployment_settings(self, **overrides: str) -> ModuleType:
        # Execute a fresh module without reloading the one Django and other tests use.
        spec = importlib.util.find_spec("config.settings")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, {"DJANGO_DEBUG": "true", **overrides}, clear=True):
            spec.loader.exec_module(module)
        return module

    def test_default_deployment_settings(self) -> None:
        defaults = self.deployment_settings()
        assert defaults.SECURE_PROXY_SSL_HEADER is None
        assert defaults.TRUSTED_PROXY_CIDRS == ()
        assert defaults.TRUSTED_PROXY_CONFIG.cidrs == ()
        assert defaults.RATE_LIMIT_WRITE == (10, 60)
        assert defaults.RATE_LIMIT_READ == (120, 60)
        assert defaults.SESSION_RUN_LEASE_SECONDS == DEFAULT_RUN_LEASE_SECONDS

    def test_deployment_settings_follow_environment_overrides(self) -> None:
        configured = self.deployment_settings(
            SECURE_PROXY_SSL_HEADER="X-Forwarded-Proto:https",
            TRUSTED_PROXY_CIDRS="192.0.2.0/24, ::1/128",
            RATE_LIMIT_READ="30,15",
            RATE_LIMIT_WRITE="42,20",
            SESSION_RUN_LEASE_SECONDS="900",
        )
        assert configured.SECURE_PROXY_SSL_HEADER == ("HTTP_X_FORWARDED_PROTO", "https")
        assert configured.TRUSTED_PROXY_CIDRS == ("192.0.2.0/24", "::1/128")
        assert configured.TRUSTED_PROXY_CONFIG.cidrs == configured.TRUSTED_PROXY_CIDRS
        assert configured.RATE_LIMIT_READ == (30, 15)
        assert configured.RATE_LIMIT_WRITE == (42, 20)
        assert configured.SESSION_RUN_LEASE_SECONDS == 900

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("SECURE_PROXY_SSL_HEADER", "X-Forwarded-Proto"),
            ("TRUSTED_PROXY_CIDRS", "invalid"),
            ("RATE_LIMIT_READ", "0,60"),
            ("RATE_LIMIT_WRITE", "invalid"),
        ],
    )
    def test_invalid_deployment_settings_fail_at_startup(self, name: str, value: str) -> None:
        with pytest.raises(RuntimeError, match=name):
            self.deployment_settings(**{name: value})

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(RATE_LIMIT_READ=(2, 60))
    def test_auth_me_restores_authenticated_user_after_login(self) -> None:
        tenant = TenantRow.objects.using("default").create(
            name="demo", slug=f"demo-{uuid4().hex[:8]}"
        )
        user = UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"user-{uuid4().hex[:8]}",
            role="member",
            password_hash=make_password("secret-pass-123"),
        )
        client = Client()
        login = client.post(
            "/api/auth/login",
            data=json.dumps({"username": user.username, "password": "secret-pass-123"}),
            content_type="application/json",
        )
        assert login.status_code == 200
        me = client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["user"]["username"] == user.username
        sessions = client.get("/api/sessions")
        assert sessions.status_code == 200
        assert client.post("/api/auth/logout").status_code == 204
        assert client.get("/api/auth/me").json() == {"user": None}
