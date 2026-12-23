from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import InboxReceipt, Message, Session
from application.events.model import EventInput
from application.events.use_case import DispatchTaskEvents, ReceiveEvent
from application.identity.model import User
from application.session.use_case import SendMessage, StopRun
from sextans_contracts import RuntimeRunRequest


class RecordingRuntime:
    def __init__(self) -> None:
        self.requests: list[RuntimeRunRequest] = []

    def start_run(self, request: RuntimeRunRequest) -> str:
        self.requests.append(request)
        return request.run_id or "run-missing"


def make_task():
    task_id = uuid4()
    tenant_id = uuid4()
    user_id = uuid4()
    Session.objects.using("session").create(
        id=task_id,
        tenant_id=tenant_id,
        user_id=user_id,
        kind="research_task",
        status="active",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    user = User(
        id=user_id, tenant_id=tenant_id, username="member", display_name="Member", role="member"
    )
    return task_id, user


@pytest.mark.django_db(databases=["default", "session"])
def test_busy_research_task_accepts_input_without_starting_a_second_main_run() -> None:
    task_id, user = make_task()
    runtime = RecordingRuntime()
    sessions = DjangoSessionRepository()
    events = DjangoEventRepository()
    send = SendMessage(sessions, runtime, events=events)

    first, first_run = send.execute(user, task_id, "第一步", "request-1")
    second, queued = send.execute(user, task_id, "同时补充约束", "request-2")

    assert first_run == runtime.requests[0].run_id
    assert len(runtime.requests) == 1
    assert queued.startswith("queued-")
    assert second.content[0]["text"] == "同时补充约束"
    assert Session.objects.using("session").get(id=task_id).active_run_id == first_run
    assert InboxReceipt.objects.using("session").get(event_id="user:request-2").status == "received"


@pytest.mark.django_db(databases=["default", "session"])
def test_completion_wakes_waiting_run_once_and_duplicate_input_has_one_message() -> None:
    task_id, user = make_task()
    runtime = RecordingRuntime()
    repository = DjangoEventRepository()
    dispatch = DispatchTaskEvents(repository, runtime)
    receive = ReceiveEvent(repository)
    SendMessage(DjangoSessionRepository(), runtime, events=repository).execute(
        user, task_id, "开始", "user-1"
    )
    Session.objects.using("session").filter(id=task_id).update(
        run_state="waiting", active_run_id=None, waiting_for=[{"operation_id": "op-1"}]
    )
    completed = EventInput(
        research_task_id=task_id,
        actor_kind="mcp",
        actor_id="deterministic",
        type="mcp.operation.completed",
        correlation_id="op-1",
        event_id="completion-1",
        payload={
            "operation_id": "op-1",
            "tool_call_id": "call-1",
            "tool_name": "compute_properties",
            "output": {"ok": True, "value": 42},
        },
    )

    receive.execute(completed)
    dispatch.execute(task_id)
    receive.execute(completed)
    dispatch.execute(task_id)
    SendMessage(DjangoSessionRepository(), runtime, events=repository).execute(
        user, task_id, "开始", "user-1"
    )

    assert len(runtime.requests) == 2
    wakeup = runtime.requests[-1]
    assert wakeup.message is None
    assert wakeup.wakeups[0].operation_id == "op-1"
    assert Message.objects.using("session").filter(session_id=task_id, role="user").count() == 1


@pytest.mark.django_db(databases=["default", "session"])
def test_waiting_run_can_be_cancelled_and_late_completion_cannot_resume_it() -> None:
    task_id, user = make_task()
    runtime = RecordingRuntime()
    runtime.cancels = []
    runtime.cancel = lambda request: runtime.cancels.append(request) or False
    events = DjangoEventRepository()
    SendMessage(DjangoSessionRepository(), runtime, events=events).execute(
        user, task_id, "开始", "cancel-user"
    )
    Session.objects.using("session").filter(id=task_id).update(
        run_state="waiting",
        active_run_id=None,
        waiting_for=[{"operation_id": "cancelled-operation"}],
    )

    _session, cancelled = StopRun(DjangoSessionRepository(), runtime).execute(
        user, task_id, "cancel-request"
    )

    assert cancelled is False
    assert len(runtime.cancels) == 1
    row = Session.objects.using("session").get(id=task_id)
    assert row.run_state == "cancelled"
    assert row.waiting_for == []
    ReceiveEvent(events).execute(
        EventInput(
            research_task_id=task_id,
            actor_kind="mcp",
            actor_id="properties",
            type="mcp.operation.completed",
            correlation_id="cancelled-operation",
            event_id="late-completion",
            payload={
                "operation_id": "cancelled-operation",
                "tool_call_id": "cancelled-call",
                "tool_name": "compute_properties",
                "output": {"ok": True},
            },
        )
    )
    DispatchTaskEvents(events, runtime).execute(task_id)
    assert len(runtime.requests) == 1
    assert (
        InboxReceipt.objects.using("session").get(event_id="late-completion").status == "received"
    )


@pytest.mark.django_db(databases=["default", "session"])
def test_waiting_for_unrelated_result_stays_queued_when_user_input_wakes_run() -> None:
    task_id, user = make_task()
    runtime = RecordingRuntime()
    events = DjangoEventRepository()
    Session.objects.using("session").filter(id=task_id).update(
        run_state="waiting",
        waiting_for=[{"operation_id": "operation-1"}],
    )
    ReceiveEvent(events).execute(
        EventInput(
            research_task_id=task_id,
            actor_kind="mcp",
            actor_id="properties",
            type="mcp.operation.completed",
            correlation_id="operation-1",
            event_id="op-1",
            payload={
                "operation_id": "operation-1",
                "tool_call_id": "call-1",
                "tool_name": "compute_properties",
                "output": {"ok": True},
            },
        )
    )
    SendMessage(DjangoSessionRepository(), runtime, events=events).execute(
        user, task_id, "补充约束", "queued-user"
    )
    ReceiveEvent(events).execute(
        EventInput(
            research_task_id=task_id,
            actor_kind="mcp",
            actor_id="properties",
            type="mcp.operation.completed",
            correlation_id="operation-2",
            event_id="op-2",
            payload={
                "operation_id": "operation-2",
                "tool_call_id": "call-2",
                "tool_name": "compute_properties",
                "output": {"ok": True},
            },
        )
    )
    DispatchTaskEvents(events, runtime).execute(task_id)
    request = runtime.requests[-1]
    assert [item.operation_id for item in request.wakeups] == ["operation-1"]
    assert request.message.content[0].text == "补充约束"
    assert InboxReceipt.objects.using("session").get(event_id="op-2").status == "received"


@pytest.mark.django_db(databases=["default", "session"])
def test_authenticated_mcp_event_is_durably_received_and_deduplicated(client) -> None:
    task_id, _user = make_task()
    Session.objects.using("session").filter(id=task_id).update(
        run_state="waiting", waiting_for=[{"operation_id": "op-http"}]
    )
    from sextans_common import InternalToken

    token = InternalToken.issue(
        secret="dev-internal-jwt-secret",
        tenant_id="tenant",
        user_id="mcp",
        request_id="receipt",
        scope="research_task:event",
    )
    event = {
        "schema_version": "1.0",
        "event_id": "http-completion",
        "research_task_id": str(task_id),
        "actor": {"kind": "mcp", "id": "properties"},
        "correlation_id": "op-http",
        "causal_id": "run-http",
        "occurred_at": "2026-01-01T00:00:00Z",
        "type": "mcp.operation.completed",
        "payload": {
            "operation_id": "op-http",
            "tool_call_id": "call-http",
            "tool_name": "compute_properties",
            "output": {"ok": True},
        },
    }
    import json

    response = client.post(
        f"/internal/research-tasks/{task_id}/events",
        data=json.dumps(event),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    repeated = client.post(
        f"/internal/research-tasks/{task_id}/events",
        data=json.dumps(event),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 202
    assert response.json()["receipt"]["sequence"] == 1
    assert repeated.json()["receipt"]["duplicate"] is True
    assert repeated.json()["receipt"]["sequence"] == 1
    unauthenticated = client.post(
        f"/internal/research-tasks/{task_id}/events",
        data=json.dumps(event),
        content_type="application/json",
    )
    assert unauthenticated.status_code == 401
