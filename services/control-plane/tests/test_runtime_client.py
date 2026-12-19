from __future__ import annotations

from uuid import UUID, uuid4

import httpx
import pytest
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
from sextans_contracts import RuntimeMessage, RuntimeRunRequest

TENANT_ID = UUID("0190f000-0000-7000-8000-000000000001")
SESSION_ID = UUID("0190f000-0000-7000-8000-000000000002")
SECRET = "s" * 32


def make_run_request() -> RuntimeRunRequest:
    return RuntimeRunRequest(
        session_id=SESSION_ID,
        tenant_id=TENANT_ID,
        user_id=uuid4(),
        stage="molecule",
        message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": "你好"}]),
        request_id="req-1",
    )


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


def make_response(status_code: int, body: dict | None = None) -> httpx.Response:
    return httpx.Response(
        status_code,
        json=body or {},
        request=httpx.Request("POST", "http://runtime/internal/sessions/x/runs"),
    )


def make_gateway(client: StubClient) -> HttpAgentRuntimeGateway:
    return HttpAgentRuntimeGateway(base_url="http://runtime", secret=SECRET, client=client)


def test_start_run_maps_bad_request_to_invalid_session_input_without_retry() -> None:
    client = StubClient(make_response(400, {"detail": "session_id mismatch"}))
    gateway = make_gateway(client)
    with pytest.raises(InvalidSessionInput) as exc:
        gateway.start_run(make_run_request())
    assert "session_id mismatch" in str(exc.value)
    assert len(client.calls) == 1


def test_start_run_maps_conflict_rate_limit_and_forbidden_to_domain_errors() -> None:
    conflict = make_gateway(StubClient(make_response(409, {"detail": "run already active"})))
    with pytest.raises(SessionBusy) as busy:
        conflict.start_run(make_run_request())
    assert busy.value.run_state == "running"

    limited = make_gateway(StubClient(make_response(429, {"detail": "too many concurrent runs"})))
    with pytest.raises(RuntimeRateLimited) as exc:
        limited.start_run(make_run_request())
    assert "too many concurrent runs" in str(exc.value)

    forbidden = make_gateway(StubClient(make_response(403, {"detail": "tenant mismatch"})))
    with pytest.raises(SessionForbidden):
        forbidden.start_run(make_run_request())

    missing = make_gateway(StubClient(make_response(404)))
    with pytest.raises(SessionNotFound):
        missing.start_run(make_run_request())


def test_start_run_maps_server_and_network_errors_to_unavailable() -> None:
    client = StubClient(make_response(503, {"detail": "runtime not ready"}))
    gateway = make_gateway(client)
    with pytest.raises(RuntimeUnavailable):
        gateway.start_run(make_run_request())
    assert len(client.calls) == 1

    offline = make_gateway(StubClient(error=httpx.ConnectError("down")))
    with pytest.raises(RuntimeUnavailable):
        offline.start_run(make_run_request())

    invalid_json = make_gateway(StubClient(make_response(202, {"unexpected": True})))
    with pytest.raises(RuntimeUnavailable):
        invalid_json.start_run(make_run_request())


def test_resume_maps_client_errors_to_domain_errors() -> None:
    from sextans_contracts import RuntimeResumeRequest

    request = RuntimeResumeRequest(
        session_id=SESSION_ID,
        tenant_id=TENANT_ID,
        user_id=uuid4(),
        interrupt_id="gate-1",
        idempotency_key="idem-1",
        response={"action": "confirm"},
        request_id="req-1",
    )
    conflict = make_gateway(StubClient(make_response(409, {"detail": "interrupt not pending"})))
    with pytest.raises(InterruptNotPending):
        conflict.resume(request, "idem-1")

    invalid = make_gateway(StubClient(make_response(400, {"detail": "Idempotency-Key mismatch"})))
    with pytest.raises(InvalidSessionInput):
        invalid.resume(request, "idem-1")

    limited = make_gateway(StubClient(make_response(429, {"detail": "too many concurrent runs"})))
    with pytest.raises(RuntimeRateLimited):
        limited.resume(request, "idem-1")


def test_draft_handoff_maps_client_errors_to_handoff_domain_errors() -> None:
    from sextans_contracts import HandoffDraftRequest

    request = HandoffDraftRequest(
        session_id=str(SESSION_ID),
        tenant_id=str(TENANT_ID),
        user_id=str(uuid4()),
        instruction="",
        request_id="req-1",
    )
    invalid = make_gateway(StubClient(make_response(400, {"detail": "bad instruction"})))
    with pytest.raises(InvalidHandoffInput):
        invalid.draft_handoff(request)

    conflict = make_gateway(StubClient(make_response(409, {"detail": "no candidates"})))
    with pytest.raises(HandoffDraftUnavailable) as exc:
        conflict.draft_handoff(request)
    assert "no candidates" in str(exc.value)

    forbidden = make_gateway(StubClient(make_response(403, {"detail": "tenant mismatch"})))
    with pytest.raises(SessionForbidden):
        forbidden.draft_handoff(request)


def test_cancel_maps_client_errors_to_domain_errors() -> None:
    from sextans_contracts import RuntimeCancelRequest

    request = RuntimeCancelRequest(
        session_id=SESSION_ID,
        tenant_id=TENANT_ID,
        user_id=uuid4(),
        run_id="run-1",
        request_id="req-1",
    )
    invalid = make_gateway(StubClient(make_response(400, {"detail": "session_id mismatch"})))
    with pytest.raises(InvalidSessionInput):
        invalid.cancel(request)

    forbidden = make_gateway(StubClient(make_response(403, {"detail": "tenant mismatch"})))
    with pytest.raises(SessionForbidden):
        forbidden.cancel(request)

    missing = make_gateway(StubClient(make_response(404)))
    with pytest.raises(SessionNotFound):
        missing.cancel(request)

    conflict = make_gateway(StubClient(make_response(409)))
    with pytest.raises(SessionBusy):
        conflict.cancel(request)


def test_gateway_reuses_shared_http_client_and_releases_it_on_shutdown(monkeypatch) -> None:
    from adapter.runtime import client as client_module

    created: list = []

    class FakeClient:
        def __init__(self, *, timeout=None):
            self.timeout = timeout
            self.calls = []
            self.closed = False
            created.append(self)

        def post(self, url, *, json=None, headers=None, timeout=None):
            self.calls.append((url, headers, timeout))
            return make_response(202, {"run_id": "run-1"})

        def close(self):
            self.closed = True

    HttpAgentRuntimeGateway.close_shared_client()
    monkeypatch.setattr(client_module.httpx, "Client", FakeClient)
    try:
        first = HttpAgentRuntimeGateway(base_url="http://runtime", secret=SECRET)
        second = HttpAgentRuntimeGateway(base_url="http://runtime", secret=SECRET)
        assert first.start_run(make_run_request()) == "run-1"
        assert second.start_run(make_run_request()) == "run-1"
        assert len(created) == 1
        assert len(created[0].calls) == 2
        HttpAgentRuntimeGateway.close_shared_client()
        assert created[0].closed is True
    finally:
        HttpAgentRuntimeGateway.close_shared_client()
