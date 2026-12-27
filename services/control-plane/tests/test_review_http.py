from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from adapter.runtime.client import HttpAgentRuntimeGateway, RuntimeUnavailable
from adapter.web.views import InterruptResumeView, SessionReviewModeView
from application.identity.model import User
from application.session.model import InterruptNotPending, Session
from django.test import RequestFactory
from sextans.common import InternalToken
from sextans.contracts import RuntimeResumeRequest

TENANT_ID = UUID("0190f000-0000-7000-8000-000000000001")
SESSION_ID = UUID("0190f000-0000-7000-8000-000000000002")


class TestReviewHttp:
    def make_user(self, role: str = "member") -> User:
        return User(
            id=uuid4(),
            tenant_id=TENANT_ID,
            username="demo",
            role=role,
            password_hash="hash",
        )

    def make_session(self, review_mode: str = "auto") -> Session:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        return Session(
            id=SESSION_ID,
            tenant_id=TENANT_ID,
            user_id=uuid4(),
            stage="molecule",
            title="测试会话",
            status="active",
            depth=0,
            created_at=now,
            updated_at=now,
            review_mode=review_mode,
        )

    def make_request(
        self, method: str, path: str, body: dict | None = None, headers: dict | None = None
    ):
        factory = RequestFactory()
        request = getattr(factory, method)(
            path,
            data=json.dumps(body or {}),
            content_type="application/json",
            **(headers or {}),
        )
        request.user = self.make_user()
        request.request_id = "req-1"
        request._dont_enforce_csrf_checks = True
        return request

    def test_patch_review_mode_returns_updated_session(self) -> None:
        request = self.make_request(
            "patch", f"/api/sessions/{SESSION_ID}/review-mode", {"mode": "manual"}
        )
        with patch("adapter.web.views.SetReviewMode") as use_case:
            use_case.return_value.execute.return_value = self.make_session("manual")
            response = SessionReviewModeView.as_view()(request, session_id=SESSION_ID)
        assert response.status_code == 200
        assert response.data["session"]["review_mode"] == "manual"
        use_case.return_value.execute.assert_called_once_with(request.user, SESSION_ID, "manual")

    def test_patch_review_mode_requires_mode(self) -> None:
        request = self.make_request("patch", f"/api/sessions/{SESSION_ID}/review-mode", {})
        response = SessionReviewModeView.as_view()(request, session_id=SESSION_ID)
        assert response.status_code == 400

    def test_resume_interrupt_returns_accepted_run_id(self) -> None:
        request = self.make_request(
            "post",
            f"/api/sessions/{SESSION_ID}/interrupts/gate-1/resume",
            {"action": "confirm"},
            {"HTTP_IDEMPOTENCY_KEY": "idem-1"},
        )
        with patch("adapter.web.views.ResumeInterrupt") as use_case:
            use_case.return_value.execute.return_value = "run-9"
            response = InterruptResumeView.as_view()(
                request, session_id=SESSION_ID, interrupt_id="gate-1"
            )
        assert response.status_code == 202
        assert response.data["run_id"] == "run-9"
        args = use_case.return_value.execute.call_args.args
        assert args[2] == "gate-1"
        assert args[3] == "confirm"
        assert args[5] == "idem-1"

    def test_resume_interrupt_requires_idempotency_header_and_action(self) -> None:
        request = self.make_request(
            "post", f"/api/sessions/{SESSION_ID}/interrupts/gate-1/resume", {"action": "confirm"}
        )
        response = InterruptResumeView.as_view()(
            request, session_id=SESSION_ID, interrupt_id="gate-1"
        )
        assert response.status_code == 400

        request = self.make_request(
            "post",
            f"/api/sessions/{SESSION_ID}/interrupts/gate-1/resume",
            {},
            {"HTTP_IDEMPOTENCY_KEY": "idem-1"},
        )
        response = InterruptResumeView.as_view()(
            request, session_id=SESSION_ID, interrupt_id="gate-1"
        )
        assert response.status_code == 400

    def test_resume_interrupt_maps_not_pending_to_conflict(self) -> None:
        request = self.make_request(
            "post",
            f"/api/sessions/{SESSION_ID}/interrupts/gate-1/resume",
            {"action": "confirm"},
            {"HTTP_IDEMPOTENCY_KEY": "idem-1"},
        )
        with patch("adapter.web.views.ResumeInterrupt") as use_case:
            use_case.return_value.execute.side_effect = InterruptNotPending("gate-1")
            response = InterruptResumeView.as_view()(
                request, session_id=SESSION_ID, interrupt_id="gate-1"
            )
        assert response.status_code == 409

    def test_runtime_gateway_resume_sends_idempotency_key_and_scope(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.update(
                {
                    "url": str(request.url),
                    "json": json.loads(request.content),
                    "headers": request.headers,
                }
            )
            return httpx.Response(202, json={"run_id": "run-5"})

        request = RuntimeResumeRequest(
            session_id=SESSION_ID,
            tenant_id=TENANT_ID,
            user_id=uuid4(),
            interrupt_id="gate-1",
            idempotency_key="idem-1",
            response={"action": "confirm"},
            request_id="req-1",
        )
        client = httpx.Client(transport=httpx.MockTransport(handler))
        gateway = HttpAgentRuntimeGateway(base_url="http://runtime", secret="s" * 32, client=client)
        run_id = gateway.resume(request, "idem-1")
        assert run_id == "run-5"
        assert captured["url"] == f"http://runtime/internal/sessions/{SESSION_ID}/resumes"
        assert captured["headers"]["Idempotency-Key"] == "idem-1"
        token = captured["headers"]["Authorization"].removeprefix("Bearer ")

        claims = InternalToken.verify(token, secret="s" * 32, required_scope="runtime:resume")
        assert claims["tenant_id"] == str(TENANT_ID)

    def test_runtime_gateway_resume_maps_conflict_and_unavailable(self) -> None:
        request = RuntimeResumeRequest(
            session_id=SESSION_ID,
            tenant_id=TENANT_ID,
            user_id=uuid4(),
            interrupt_id="gate-1",
            idempotency_key="idem-1",
            response={"action": "confirm"},
            request_id="req-1",
        )
        conflict_client = httpx.Client(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(409, json={"detail": "interrupt not pending"})
            )
        )
        with pytest.raises(InterruptNotPending):
            HttpAgentRuntimeGateway(
                base_url="http://runtime", secret="s" * 32, client=conflict_client
            ).resume(request, "idem-1")

        def offline(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down", request=_request)

        offline_client = httpx.Client(transport=httpx.MockTransport(offline))
        with pytest.raises(RuntimeUnavailable):
            HttpAgentRuntimeGateway(
                base_url="http://runtime", secret="s" * 32, client=offline_client
            ).resume(request, "idem-1")
