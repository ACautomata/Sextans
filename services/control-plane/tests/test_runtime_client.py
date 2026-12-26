from __future__ import annotations

from functools import partial
from uuid import UUID, uuid4

import httpx
import pytest
from adapter.runtime import client as client_module
from adapter.runtime.client import (
    HttpAgentRuntimeGateway,
    RuntimeUnavailable,
)
from application.handoff.model import HandoffDraftUnavailable, InvalidHandoffInput
from application.session.model import (
    InterruptNotPending,
    InvalidSessionInput,
    RuntimeRateLimited,
    SessionBusy,
    SessionForbidden,
    SessionNotFound,
)
from sextans.contracts import (
    HandoffDraftRequest,
    RuntimeCancelRequest,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
)

TENANT_ID = UUID("0190f000-0000-7000-8000-000000000001")
SESSION_ID = UUID("0190f000-0000-7000-8000-000000000002")
SECRET = "s" * 32


class StubClient:
    def __init__(self, response: httpx.Response | None = None, error: Exception | None = None):
        self.response = response
        self.error = error
        self.calls: list[dict] = []
        self.closed = False

    def post(self, url, *, json=None, headers=None, timeout=None) -> httpx.Response:
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response


class RecordingHttpClient:
    def __init__(self, created: list, response: httpx.Response, *, timeout=None) -> None:
        self.response = response
        self.timeout = timeout
        self.calls = []
        self.closed = False
        created.append(self)

    def post(self, url, *, json=None, headers=None, timeout=None):
        self.calls.append((url, headers, timeout))
        return self.response

    def close(self):
        self.closed = True


class TestRuntimeClient:
    def make_run_request(self) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=SESSION_ID,
            tenant_id=TENANT_ID,
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": "你好"}]),
            request_id="req-1",
        )

    def make_response(self, status_code: int, body: dict | None = None) -> httpx.Response:
        return httpx.Response(
            status_code,
            json=body or {},
            request=httpx.Request("POST", "http://runtime/internal/sessions/x/runs"),
        )

    def make_gateway(self, client: StubClient) -> HttpAgentRuntimeGateway:
        return HttpAgentRuntimeGateway(base_url="http://runtime", secret=SECRET, client=client)

    def test_start_run_maps_bad_request_to_invalid_session_input_without_retry(self) -> None:
        client = StubClient(self.make_response(400, {"detail": "session_id mismatch"}))
        gateway = self.make_gateway(client)
        with pytest.raises(InvalidSessionInput) as exc:
            gateway.start_run(self.make_run_request())
        assert "session_id mismatch" in str(exc.value)
        assert len(client.calls) == 1

    def test_start_run_maps_conflict_rate_limit_and_forbidden_to_domain_errors(self) -> None:
        conflict = self.make_gateway(
            StubClient(self.make_response(409, {"detail": "run already active"}))
        )
        with pytest.raises(SessionBusy) as busy:
            conflict.start_run(self.make_run_request())
        assert busy.value.run_state == "running"

        limited = self.make_gateway(
            StubClient(self.make_response(429, {"detail": "too many concurrent runs"}))
        )
        with pytest.raises(RuntimeRateLimited) as exc:
            limited.start_run(self.make_run_request())
        assert "too many concurrent runs" in str(exc.value)

        forbidden = self.make_gateway(
            StubClient(self.make_response(403, {"detail": "tenant mismatch"}))
        )
        with pytest.raises(SessionForbidden):
            forbidden.start_run(self.make_run_request())

        missing = self.make_gateway(StubClient(self.make_response(404)))
        with pytest.raises(SessionNotFound):
            missing.start_run(self.make_run_request())

    def test_start_run_maps_server_and_network_errors_to_unavailable(self) -> None:
        client = StubClient(self.make_response(503, {"detail": "runtime not ready"}))
        gateway = self.make_gateway(client)
        with pytest.raises(RuntimeUnavailable):
            gateway.start_run(self.make_run_request())
        assert len(client.calls) == 1

        offline = self.make_gateway(StubClient(error=httpx.ConnectError("down")))
        with pytest.raises(RuntimeUnavailable):
            offline.start_run(self.make_run_request())

        invalid_json = self.make_gateway(StubClient(self.make_response(202, {"unexpected": True})))
        with pytest.raises(RuntimeUnavailable):
            invalid_json.start_run(self.make_run_request())

    def test_resume_maps_client_errors_to_domain_errors(self) -> None:
        request = RuntimeResumeRequest(
            session_id=SESSION_ID,
            tenant_id=TENANT_ID,
            user_id=uuid4(),
            interrupt_id="gate-1",
            idempotency_key="idem-1",
            response={"action": "confirm"},
            request_id="req-1",
        )
        conflict = self.make_gateway(
            StubClient(self.make_response(409, {"detail": "interrupt not pending"}))
        )
        with pytest.raises(InterruptNotPending):
            conflict.resume(request, "idem-1")

        invalid = self.make_gateway(
            StubClient(self.make_response(400, {"detail": "Idempotency-Key mismatch"}))
        )
        with pytest.raises(InvalidSessionInput):
            invalid.resume(request, "idem-1")

        limited = self.make_gateway(
            StubClient(self.make_response(429, {"detail": "too many concurrent runs"}))
        )
        with pytest.raises(RuntimeRateLimited):
            limited.resume(request, "idem-1")

    def test_draft_handoff_maps_client_errors_to_handoff_domain_errors(self) -> None:
        request = HandoffDraftRequest(
            session_id=str(SESSION_ID),
            tenant_id=str(TENANT_ID),
            user_id=str(uuid4()),
            instruction="",
            request_id="req-1",
        )
        invalid = self.make_gateway(
            StubClient(self.make_response(400, {"detail": "bad instruction"}))
        )
        with pytest.raises(InvalidHandoffInput):
            invalid.draft_handoff(request)

        conflict = self.make_gateway(
            StubClient(self.make_response(409, {"detail": "no candidates"}))
        )
        with pytest.raises(HandoffDraftUnavailable) as exc:
            conflict.draft_handoff(request)
        assert "no candidates" in str(exc.value)

        forbidden = self.make_gateway(
            StubClient(self.make_response(403, {"detail": "tenant mismatch"}))
        )
        with pytest.raises(SessionForbidden):
            forbidden.draft_handoff(request)

    def test_cancel_maps_client_errors_to_domain_errors(self) -> None:
        request = RuntimeCancelRequest(
            session_id=SESSION_ID,
            tenant_id=TENANT_ID,
            user_id=uuid4(),
            run_id="run-1",
            request_id="req-1",
        )
        invalid = self.make_gateway(
            StubClient(self.make_response(400, {"detail": "session_id mismatch"}))
        )
        with pytest.raises(InvalidSessionInput):
            invalid.cancel(request)

        forbidden = self.make_gateway(
            StubClient(self.make_response(403, {"detail": "tenant mismatch"}))
        )
        with pytest.raises(SessionForbidden):
            forbidden.cancel(request)

        missing = self.make_gateway(StubClient(self.make_response(404)))
        with pytest.raises(SessionNotFound):
            missing.cancel(request)

        conflict = self.make_gateway(StubClient(self.make_response(409)))
        with pytest.raises(SessionBusy):
            conflict.cancel(request)

    def test_gateway_reuses_shared_http_client_and_releases_it_on_shutdown(
        self, monkeypatch
    ) -> None:
        created: list = []

        HttpAgentRuntimeGateway.close_shared_client()
        monkeypatch.setattr(
            client_module.httpx,
            "Client",
            partial(RecordingHttpClient, created, self.make_response(202, {"run_id": "run-1"})),
        )
        try:
            first = HttpAgentRuntimeGateway(base_url="http://runtime", secret=SECRET)
            second = HttpAgentRuntimeGateway(base_url="http://runtime", secret=SECRET)
            assert first.start_run(self.make_run_request()) == "run-1"
            assert second.start_run(self.make_run_request()) == "run-1"
            assert len(created) == 1
            assert len(created[0].calls) == 2
            HttpAgentRuntimeGateway.close_shared_client()
            assert created[0].closed is True
        finally:
            HttpAgentRuntimeGateway.close_shared_client()
