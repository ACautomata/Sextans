from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.web.health import ReadinessProbe
from adapter.web.metrics import ControlPlaneMetrics, MetricsMiddleware
from adapter.web.middleware import RequestIDMiddleware
from application.session.model import Session
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.http import HttpResponse
from django.test import Client, RequestFactory
from sextans.common import LogContext
from sextans.contracts import SSEEvent, SSEEventType


class FakeEventReader:
    """SSE event reader double that yields two scripted message deltas."""

    def __init__(self, make_event: Callable[[str, str], SSEEvent]) -> None:
        self._make_event = make_event

    def read_after(self, session_id, after_id, block_ms):
        async def iterate():
            yield "11-0", self._make_event("e2", "继续输出")
            yield "12-0", self._make_event("e3", "完成")

        return iterate()


class ResolvedRoute:
    """Route metadata exposed to middleware as request.resolver_match."""

    def __init__(self, route: str) -> None:
        self.route = route


class TestControlPlaneObservability:
    def create_user(self) -> UserRow:
        tenant = TenantRow.objects.using("default").create(
            name="demo", slug=f"demo-{uuid4().hex[:8]}"
        )
        return UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"user-{uuid4().hex[:8]}",
            role="member",
            email=f"{uuid4().hex[:6]}@example.com",
            password_hash=make_password("demo1234"),
        )

    def login_client(self, client: Client, user: UserRow) -> None:
        session = client.session
        session["user_id"] = str(user.id)
        session.save()

    def create_session_row(self, user: UserRow) -> Session:
        session = Session.create(
            tenant_id=user.tenant_id,
            user_id=user.id,
            title="会话",
            now=datetime.now(UTC),
        )
        DjangoSessionRepository().add(session)
        return session

    def make_event(self, event_id: str, delta: str) -> SSEEvent:
        return SSEEvent(
            id=event_id,
            type=SSEEventType.MESSAGE_DELTA,
            session_id="s1",
            data={"run_id": "run-1", "delta": delta},
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    @pytest.fixture(autouse=True)
    def reset_metrics(self):
        ControlPlaneMetrics.reset()
        yield
        ControlPlaneMetrics.reset()

    def test_metrics_endpoint_is_anonymous_and_prometheus_text(self) -> None:
        response = Client().get("/metrics")
        assert response.status_code == 200
        assert response["Content-Type"].startswith("text/plain")
        body = response.content.decode()
        assert 'sextans_build_info{service="control-plane"' in body

    def test_metrics_endpoint_records_http_requests_and_errors(self) -> None:
        client = Client()
        client.get("/healthz")
        response = client.get("/metrics")
        body = response.content.decode()
        assert (
            'sextans_http_requests_total{method="GET",route="/healthz",'
            'service="control-plane",status="200"} 1.0'
        ) in body
        assert "sextans_http_request_duration_seconds_count" in body

    def test_metrics_endpoint_counts_500_as_error(self) -> None:
        factory = RequestFactory()
        middleware = MetricsMiddleware(lambda _request: HttpResponse("boom", status=500))
        middleware(factory.get("/api/boom"))
        body = ControlPlaneMetrics.service().render()
        assert (
            'sextans_http_errors_total{method="GET",route="/api/boom",'
            'service="control-plane",status="500"} 1.0'
        ) in body

    def test_readyz_reports_postgres_redis_and_minio(self, monkeypatch) -> None:
        monkeypatch.setattr(ReadinessProbe, "postgres_status", staticmethod(lambda: "ok"))
        monkeypatch.setattr(ReadinessProbe, "redis_status", staticmethod(lambda: "ok"))
        monkeypatch.setattr(ReadinessProbe, "minio_status", staticmethod(lambda: "ok"))
        response = Client().get("/readyz")
        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "ok"
        assert payload["checks"] == {"postgres": "ok", "redis": "ok", "minio": "ok"}

    def test_readyz_returns_503_when_minio_unreachable(self, monkeypatch) -> None:
        monkeypatch.setattr(ReadinessProbe, "postgres_status", staticmethod(lambda: "ok"))
        monkeypatch.setattr(ReadinessProbe, "redis_status", staticmethod(lambda: "ok"))
        monkeypatch.setattr(ReadinessProbe, "minio_status", staticmethod(lambda: "error"))
        response = Client().get("/readyz")
        assert response.status_code == 503
        assert response.json()["checks"]["minio"] == "error"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_sse_connections_gauge_tracks_open_streams(self) -> None:
        user = self.create_user()
        session = self.create_session_row(user)
        client = Client()
        self.login_client(client, user)
        metrics = ControlPlaneMetrics.service()
        with patch(
            "adapter.web.views.RedisEventStreamReader",
            return_value=FakeEventReader(self.make_event),
        ):
            response = client.get(f"/api/sessions/{session.id}/events")

            async def consume() -> list[str]:
                chunks: list[str] = []
                iterator = response.streaming_content.__aiter__()
                first = await iterator.__anext__()
                chunks.append(first.decode() if isinstance(first, bytes) else first)
                assert 'sextans_sse_connections{service="control-plane"} 1.0' in metrics.render()
                async for chunk in iterator:
                    chunks.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
                return chunks

            asyncio.run(consume())
        assert 'sextans_sse_connections{service="control-plane"} 0.0' in metrics.render()

    def test_request_id_middleware_binds_log_context(self) -> None:
        factory = RequestFactory()
        captured: dict[str, str | None] = {}

        def get_response(request):
            captured.update(LogContext.snapshot())
            return HttpResponse("ok")

        middleware = RequestIDMiddleware(get_response)
        session_id = str(uuid4())
        middleware(factory.get(f"/api/sessions/{session_id}/messages", HTTP_X_REQUEST_ID="req-9"))
        assert captured["request_id"] == "req-9"
        assert captured["session_id"] == session_id
        assert LogContext.snapshot()["request_id"] is None

    def test_control_plane_logging_uses_json_formatter_with_redaction(self) -> None:
        assert settings.LOGGING["formatters"]["json"]["()"] == "sextans.common.JsonLogFormatter"
        assert settings.LOGGING["filters"]["redact"]["()"] == "sextans.common.RedactingFilter"
        assert settings.LOGGING["handlers"]["console"]["filters"] == ["redact"]

    def test_metrics_middleware_uses_resolved_route_template(self) -> None:
        factory = RequestFactory()

        def get_response(request):
            request.resolver_match = ResolvedRoute("api/sessions/<uuid:session_id>")
            return HttpResponse("ok")

        middleware = MetricsMiddleware(get_response)
        middleware(factory.get(f"/api/sessions/{uuid4()}"))
        body = ControlPlaneMetrics.service().render()
        assert 'route="/api/sessions/<uuid:session_id>"' in body
