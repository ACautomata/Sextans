from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event, Lock
from unittest.mock import patch
from uuid import uuid4

import pytest
from adapter.db.collaboration_repository import DjangoTeammateRepository
from adapter.db.confirmation_repository import DjangoConfirmationRepository
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import InboxReceipt, Message, Session, TaskEvent, TaskEventOutbox
from adapter.events.task_events import TaskEventProjection
from application.collaboration.model import CollaborationScope
from application.events.model import EventInput
from application.events.use_case import DispatchTaskEvents, ReceiveEvent
from application.identity.model import User
from application.session.model import InterruptNotPending
from application.session.use_case import RecordSessionStatus, ResumeInterrupt, SendMessage, StopRun
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.db import connections
from sextans.common import InternalToken
from sextans.contracts import (
    CreateTeammateInput,
    InterruptAction,
    RunState,
    RuntimeRunRequest,
    SSEEvent,
    SSEEventType,
)
from testsupport.confirmation_fixtures import confirmations


class RecordingRuntime:
    def __init__(self) -> None:
        self.requests: list[RuntimeRunRequest] = []
        self.cancels: list[str] = []

    def start_run(self, request: RuntimeRunRequest) -> str:
        self.requests.append(request)
        return request.run_id or "run-missing"

    def cancel(self, request) -> bool:
        self.cancels.append(request.run_id)
        return False


class BlockingRuntime:
    def __init__(self) -> None:
        self.requests: list[RuntimeRunRequest] = []
        self._lock = Lock()
        self.entered = Event()
        self.release = Event()

    def start_run(self, request: RuntimeRunRequest) -> str:
        with self._lock:
            self.requests.append(request)
        self.entered.set()
        assert self.release.wait(timeout=10)
        return request.run_id or "run-missing"


class TaskFixtures:
    """Creates persisted research-task sessions shared with external test modules."""

    def make_task(self):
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


_task_fixtures = TaskFixtures()
make_task = _task_fixtures.make_task


class TestResearchTaskDispatch:
    make_task = _task_fixtures.make_task

    @pytest.mark.django_db(transaction=True, databases=["default", "session"])
    def test_stop_during_delivery_keeps_owner_until_its_status_arrives(self) -> None:
        task_id, user = self.make_task()
        starting = BlockingRuntime()
        next_runtime = RecordingRuntime()
        sessions = DjangoSessionRepository()
        events = DjangoEventRepository()

        def first_request():
            try:
                return SendMessage(sessions, starting, events=events).execute(
                    user, task_id, "开始", "request-1"
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(first_request)
            try:
                assert starting.entered.wait(timeout=10)
                owner = starting.requests[0].run_id
                _, cancelled = StopRun(sessions, next_runtime, events=events).execute(
                    user, task_id, "stop"
                )
                assert not cancelled and next_runtime.cancels == [owner]
                _, second = SendMessage(sessions, next_runtime, events=events).execute(
                    user, task_id, "补充约束", "request-2"
                )
                assert second.startswith("queued-")
                assert next_runtime.requests == []
                assert sessions.get(user.tenant_id, task_id).active_run_id == owner
            finally:
                starting.release.set()
            assert first.result(timeout=10)[1] == owner

        status = RecordSessionStatus(sessions)
        assert status.execute(user.tenant_id, task_id, "running", owner).active_run_id == owner
        assert status.execute(user.tenant_id, task_id, "idle", owner).run_state == "idle"
        dispatch = DispatchTaskEvents(events, next_runtime)
        assert dispatch.execute(task_id).started
        assert len(next_runtime.requests) == 1
        assert next_runtime.requests[0].message.content[0].text == "补充约束"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_stop_receipt_cannot_wake_idle_or_cancel_the_next_run(self) -> None:
        task_id, user = self.make_task()
        runtime = RecordingRuntime()
        sessions = DjangoSessionRepository()
        events = DjangoEventRepository()
        send = SendMessage(sessions, runtime, events=events)
        stop = StopRun(sessions, runtime, events=events)
        _, first = send.execute(user, task_id, "第一条", "first")
        stop.execute(user, task_id, "stop-1")
        RecordSessionStatus(sessions).execute(user.tenant_id, task_id, "idle", first)

        assert not DispatchTaskEvents(events, runtime).execute(task_id).started
        assert task_id not in events.tasks_with_received_events()
        _, second = send.execute(user, task_id, "第二条", "second")
        stop.execute(user, task_id, "stop-1")
        assert runtime.cancels == [first]
        assert sessions.get(user.tenant_id, task_id).active_run_id == second

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize("initial", ["idle", "cancelled", "legacy"])
    def test_retried_stop_does_not_bind_to_later_run(self, initial: str) -> None:
        task_id, user = self.make_task()
        runtime = RecordingRuntime()
        sessions = DjangoSessionRepository()
        events = DjangoEventRepository()
        stop = StopRun(sessions, runtime, events=events)
        if initial == "legacy":
            events.receive(
                EventInput(
                    research_task_id=task_id,
                    actor_kind="user",
                    actor_id=str(user.id),
                    type="run.cancel_requested",
                    correlation_id="retry",
                    event_id="cancel:retry",
                    causal_id="old-run",
                    payload={"run_id": "old-run"},
                )
            )
        else:
            Session.objects.using("session").filter(id=task_id).update(run_state=initial)
            stop.execute(user, task_id, "retry")
            assert task_id not in events.tasks_with_received_events()
        send = SendMessage(sessions, runtime, events=events)
        _, run_id = send.execute(user, task_id, "继续", "new")
        stop.execute(user, task_id, "retry")
        assert runtime.cancels == []
        assert sessions.get(user.tenant_id, task_id).active_run_id == run_id
        stops = [e for e in events.events_for_task(task_id) if e.type == "run.cancel_requested"]
        assert len(stops) == 1

        other_id, other_user = self.make_task()
        _, other_run = send.execute(other_user, other_id, "继续", "new")
        stop.execute(other_user, other_id, "retry")
        assert runtime.cancels == [other_run]

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize("lost_ack", [False, True])
    def test_pending_outbox_cannot_restart_stopped_run_after_runtime_restart(
        self, lost_ack: bool
    ) -> None:
        task_id, user = self.make_task()
        sessions = DjangoSessionRepository()
        events = DjangoEventRepository()
        ReceiveEvent(events).execute(
            EventInput(
                research_task_id=task_id,
                actor_kind="user",
                actor_id=str(user.id),
                type="user.message.received",
                correlation_id="first",
                payload={"content": [{"type": "text", "text": "第一条"}]},
            )
        )
        assert events.dispatch(task_id, "pending").request is not None
        if lost_ack:
            expired = datetime.now(UTC) - timedelta(seconds=settings.SESSION_RUN_LEASE_SECONDS + 1)
            Session.objects.using("session").filter(id=task_id).update(run_claimed_at=expired)
            started = RecordingRuntime()

            def accept_then_disconnect(request):
                started.start_run(request)
                raise TimeoutError

            with pytest.raises(TimeoutError):
                events.deliver_pending_run("pending", accept_then_disconnect)
            assert len(started.requests) == 1
        StopRun(sessions, RecordingRuntime(), events=events).execute(user, task_id, "stop")

        restarted = RecordingRuntime()
        send = SendMessage(sessions, restarted, events=events)
        assert send.execute(user, task_id, "第二条", "second")[1].startswith("queued-")
        assert events.publish_pending(restarted) == 0
        assert not events.list_pending_outbox()
        assert not DispatchTaskEvents(events, restarted).execute(task_id).started
        assert restarted.requests == []
        assert sessions.get(user.tenant_id, task_id).active_run_id == "pending"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_requested_stop_unblocks_queued_input_only_after_lease_expiry(self) -> None:
        task_id, user = self.make_task()
        sessions = DjangoSessionRepository()
        events = DjangoEventRepository()
        runtime = RecordingRuntime()
        send = SendMessage(sessions, runtime, events=events)
        _, first = send.execute(user, task_id, "开始", "first")
        StopRun(sessions, runtime, events=events).execute(user, task_id, "stop")
        assert send.execute(user, task_id, "继续", "second")[1].startswith("queued-")
        assert sessions.get(user.tenant_id, task_id).active_run_id == first
        assert task_id in events.tasks_with_received_events()

        expired = datetime.now(UTC) - timedelta(seconds=settings.SESSION_RUN_LEASE_SECONDS + 1)
        Session.objects.using("session").filter(id=task_id).update(run_claimed_at=expired)
        dispatch = DispatchTaskEvents(events, runtime)
        recovered = dispatch.execute(task_id)
        assert recovered.started and recovered.run_id != first
        assert runtime.requests[-1].message.content[0].text == "继续"
        assert not dispatch.execute(task_id).started
        assert len(runtime.requests) == 2
        assert task_id not in events.tasks_with_received_events()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_busy_research_task_accepts_input_without_starting_a_second_main_run(self) -> None:
        task_id, user = self.make_task()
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
        receipt = InboxReceipt.objects.using("session").get(event_id=f"user:{task_id}:request-2")
        assert receipt.status == "received"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_completion_wakes_waiting_run_once_and_duplicate_input_has_one_message(self) -> None:
        task_id, user = self.make_task()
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
    def test_waiting_run_can_be_cancelled_and_late_completion_cannot_resume_it(self) -> None:
        task_id, user = self.make_task()
        runtime = RecordingRuntime()
        events = DjangoEventRepository()
        SendMessage(DjangoSessionRepository(), runtime, events=events).execute(
            user, task_id, "开始", "cancel-user"
        )
        Session.objects.using("session").filter(id=task_id).update(
            run_state="waiting",
            active_run_id=None,
            waiting_for=[{"operation_id": "cancelled-operation"}],
        )

        _session, cancelled = StopRun(DjangoSessionRepository(), runtime, events=events).execute(
            user, task_id, "cancel-request"
        )

        assert cancelled is False
        # No owner remains while waiting. A wildcard request could stop a new run.
        assert runtime.cancels == []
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
            InboxReceipt.objects.using("session").get(event_id="late-completion").status
            == "received"
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_stop_of_ownerless_wait_rolls_back_receipt_on_failed_transition(self) -> None:
        task_id, user = self.make_task()
        sessions = DjangoSessionRepository()
        events = DjangoEventRepository()
        runtime = RecordingRuntime()
        stop = StopRun(sessions, runtime, events=events)
        Session.objects.using("session").filter(id=task_id).update(
            run_state="waiting", waiting_for=[{"operation_id": "operation"}]
        )
        with (
            patch.object(sessions, "set_run_state", side_effect=RuntimeError("write failed")),
            pytest.raises(RuntimeError, match="write failed"),
        ):
            stop.execute(user, task_id, "stop")
        assert not events.events_for_task(task_id)
        assert not DispatchTaskEvents(events, runtime).execute(task_id).started
        stopped, _ = stop.execute(user, task_id, "stop")
        assert stopped.run_state == "cancelled"
        assert stopped.waiting_for == []
        assert task_id not in events.tasks_with_received_events()
        assert runtime.cancels == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_old_stop_cannot_clear_replacement_ownerless_wait(self) -> None:
        task_id, user = self.make_task()
        sessions = DjangoSessionRepository()
        events = DjangoEventRepository()
        runtime = RecordingRuntime()
        row = Session.objects.using("session").filter(id=task_id)
        row.update(run_state="waiting", waiting_for=[{"operation_id": "first"}])
        receive = events.receive

        def new_wait(event):
            receipt = receive(event)
            row.update(waiting_for=[{"operation_id": "second"}], updated_at=datetime.now(UTC))
            return receipt

        with patch.object(events, "receive", side_effect=new_wait):
            StopRun(sessions, runtime, events=events).execute(user, task_id, "stop")
        current = sessions.get(user.tenant_id, task_id)
        assert current.run_state == "waiting"
        assert current.waiting_for == [{"operation_id": "second"}]
        assert runtime.cancels == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_waiting_for_unrelated_result_stays_queued_when_user_input_wakes_run(self) -> None:
        task_id, user = self.make_task()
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
    def test_authenticated_mcp_event_is_durably_received_and_deduplicated(self, client) -> None:
        task_id, _user = self.make_task()
        Session.objects.using("session").filter(id=task_id).update(
            run_state="waiting", waiting_for=[{"operation_id": "op-http"}]
        )

        task = Session.objects.using("session").get(id=task_id)
        token = InternalToken.issue(
            secret=settings.INTERNAL_JWT_SECRET,
            tenant_id=str(task.tenant_id),
            user_id=str(task.user_id),
            session_id=str(task_id),
            request_id="receipt",
            scope="research_task:event",
            actor_kind="mcp",
            actor_id="properties",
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

    @pytest.mark.django_db(databases=["default", "session"])
    def test_archive_failed_runtime_status_is_persisted_as_a_terminal_run(self) -> None:
        task_id, user = self.make_task()
        repository = DjangoSessionRepository()
        RecordSessionStatus(repository).execute(
            user.tenant_id, task_id, RunState.ARCHIVE_FAILED.value, run_id=None
        )

        session = Session.objects.using("session").get(id=task_id)
        assert session.run_state == "archive_failed"
        assert session.active_run_id is None
        assert session.waiting_for == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_new_message_after_cancellation_starts_without_reviving_late_completion(self) -> None:
        task_id, user = self.make_task()
        runtime = RecordingRuntime()
        events = DjangoEventRepository()
        sessions = DjangoSessionRepository()
        Session.objects.using("session").filter(id=task_id).update(
            run_state="cancelled", active_run_id=None, waiting_for=[]
        )
        ReceiveEvent(events).execute(
            EventInput(
                research_task_id=task_id,
                actor_kind="user",
                actor_id=str(user.id),
                type="run.cancel_requested",
                correlation_id="cancel-1",
                event_id="cancel-1",
                payload={"run_id": "old-run"},
            )
        )

        SendMessage(sessions, runtime, events=events).execute(
            user, task_id, "取消后新的研究目标", "new-user"
        )

        assert len(runtime.requests) == 1
        assert runtime.requests[0].message.content[0].text == "取消后新的研究目标"
        assert InboxReceipt.objects.using("session").get(event_id="cancel-1").status == "processed"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_wait_projection_atomically_releases_run_and_deduplicates(self) -> None:
        task_id, _user = self.make_task()
        Session.objects.using("session").filter(id=task_id).update(
            run_state="running", active_run_id="run-wait"
        )
        event = SSEEvent(
            id="wait-event",
            type=SSEEventType.OPERATION_WAITING,
            session_id=str(task_id),
            created_at=datetime.now(UTC),
            data={
                "run_id": "run-wait",
                "tenant_id": str(_user.tenant_id),
                "operation_ids": ["operation-wait"],
            },
        )
        projection = TaskEventProjection()

        projection.handle(event)
        projection.handle(event)

        task = Session.objects.using("session").get(id=task_id)
        assert task.run_state == "waiting"
        assert task.active_run_id is None
        assert task.waiting_for == [{"operation_id": "operation-wait"}]
        assert InboxReceipt.objects.using("session").filter(task_id=task_id).count() == 1

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize("state", ["interrupted", "waiting", "idle"])
    def test_stale_main_decision_can_neither_resume_another_gate_nor_wake_it(
        self, state: str
    ) -> None:
        task_id, user = self.make_task()
        events = DjangoEventRepository()
        runtime = RecordingRuntime()
        sessions = DjangoSessionRepository()
        task = Session.objects.using("session").filter(id=task_id)
        task.update(run_state="interrupted", active_run_id="old")
        original = sessions.get(user.tenant_id, task_id)
        task.update(run_state=state, active_run_id="new" if state == "interrupted" else None)
        resume = ResumeInterrupt(sessions, runtime, events=events)
        with (
            patch.object(sessions, "get", return_value=original),
            pytest.raises(InterruptNotPending),
        ):
            resume.execute(user, task_id, "old-gate", "confirm", None, "key", "request")
        assert not events.events_for_task(task_id)

        events.receive(
            EventInput(
                research_task_id=task_id,
                actor_kind="user",
                actor_id=str(user.id),
                type="interrupt.rejected",
                correlation_id="old-gate",
                causal_id="old",
                payload={
                    "interrupt_id": "old-gate",
                    "idempotency_key": "previous",
                    "response": {"action": "reject"},
                },
            )
        )
        assert not DispatchTaskEvents(events, runtime).execute(task_id).started
        assert task_id not in events.tasks_with_received_events()
        assert sessions.get(user.tenant_id, task_id).run_state == state
        assert runtime.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize("released", [False, True])
    def test_human_decision_uses_mailbox_and_operation_completion_cannot_open_gate(
        self, released: bool
    ) -> None:
        task_id, user = self.make_task()
        runtime = RecordingRuntime()
        sessions = DjangoSessionRepository()
        events = DjangoEventRepository()
        Session.objects.using("session").filter(id=task_id).update(
            run_state="interrupted", active_run_id="gated-run"
        )
        confirmations.main(task_id)
        if released:
            events.release_run(task_id, "gated-run")
        resume = ResumeInterrupt(
            sessions, runtime, events=events, confirmations=DjangoConfirmationRepository()
        )
        ReceiveEvent(events).execute(
            EventInput(
                research_task_id=task_id,
                actor_kind="mcp",
                actor_id="properties",
                type="mcp.operation.completed",
                correlation_id="late-op",
                event_id="gated-completion",
                payload={"operation_id": "late-op", "tool_call_id": "call", "output": {"ok": True}},
            )
        )
        DispatchTaskEvents(events, runtime).execute(task_id)
        assert runtime.requests == []

        run_id = resume.execute(
            user,
            task_id,
            "gate-1",
            InterruptAction.CONFIRM.value,
            None,
            "human-1",
            "request-human",
        )

        assert run_id == runtime.requests[0].run_id
        assert runtime.requests[0].resume.interrupt_id == "gate-1"
        assert runtime.requests[0].wakeups == []
        late = InboxReceipt.objects.using("session").get(event_id="gated-completion")
        assert late.status == "received"
        with pytest.raises(InterruptNotPending):
            resume.execute(
                user,
                task_id,
                "gate-1",
                InterruptAction.CONFIRM.value,
                None,
                "human-2",
                "request-human-2",
            )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_human_decision_outbox_recovers_same_run_after_transport_failure(self) -> None:
        task_id, user = self.make_task()
        runtime = RecordingRuntime()
        sessions = DjangoSessionRepository()
        events = DjangoEventRepository()
        Session.objects.using("session").filter(id=task_id).update(
            run_state="interrupted", active_run_id="gated-run"
        )
        confirmations.main(task_id)
        resume = ResumeInterrupt(
            sessions, runtime, events=events, confirmations=DjangoConfirmationRepository()
        )
        original_start = runtime.start_run
        runtime.start_run = lambda request: (_ for _ in ()).throw(RuntimeError("transport down"))
        with pytest.raises(RuntimeError, match="transport down"):
            resume.execute(
                user, task_id, "gate-1", "confirm", None, "human-retry", "request-human"
            )
        task = Session.objects.using("session").get(id=task_id)
        failed_run = task.active_run_id
        assert failed_run is not None
        assert events.outbox_for_run(failed_run).published_at is None
        assert (
            InboxReceipt.objects.using("session")
            .get(event_id=f"interrupt:{task_id}:human-retry")
            .status
            == "processed"
        )

        runtime.start_run = original_start
        replay = resume.execute(
            user,
            task_id,
            "gate-1",
            InterruptAction.CONFIRM.value,
            None,
            "human-retry",
            "request-retry",
        )
        assert replay == failed_run
        assert len(runtime.requests) == 1
        assert runtime.requests[0].resume.idempotency_key == "human-retry"
        assert events.outbox_for_run(failed_run).published_at is not None

        RecordSessionStatus(sessions).execute(user.tenant_id, task_id, "idle", replay)
        events.receive(
            EventInput(
                research_task_id=task_id,
                actor_kind="user",
                actor_id=str(user.id),
                type="user.message.received",
                correlation_id="next",
                payload={"content": [{"type": "text", "text": "新消息"}]},
            )
        )
        assert (
            resume.execute(
                user, task_id, "gate-1", "confirm", None, "human-retry", "retry-after-idle"
            )
            == replay
        )
        assert len(runtime.requests) == 1
        next_turn = DispatchTaskEvents(events, runtime).execute(task_id)
        assert next_turn.started and next_turn.run_id != replay

    @pytest.mark.django_db(transaction=True, databases=["default", "session"])
    def test_failed_wait_marker_rolls_back_event_state_and_outbox(self) -> None:
        task_id, user = self.make_task()
        Session.objects.using("session").filter(id=task_id).update(
            run_state="running", active_run_id="run-rollback"
        )
        event = SSEEvent(
            id="wait-rollback",
            type=SSEEventType.OPERATION_WAITING,
            session_id=str(task_id),
            created_at=datetime.now(UTC),
            data={
                "run_id": "run-rollback",
                "tenant_id": str(user.tenant_id),
                "operation_ids": ["operation-rollback"],
            },
        )
        with (
            patch(
                "django.db.models.query.QuerySet.get_or_create",
                side_effect=RuntimeError("outbox unavailable"),
            ),
            pytest.raises(RuntimeError, match="outbox unavailable"),
        ):
            TaskEventProjection().handle(event)
        task = Session.objects.using("session").get(id=task_id)
        assert task.run_state == "running"
        assert task.active_run_id == "run-rollback"
        assert task.waiting_for == []
        assert not TaskEvent.objects.using("session").filter(event_id="wait-rollback").exists()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_session_response_restores_authoritative_wait_without_redis_replay(
        self, client
    ) -> None:
        task_id, user = self.make_task()
        Session.objects.using("session").filter(id=task_id).update(
            run_state="waiting", waiting_for=[{"operation_id": "durable-operation"}]
        )
        TenantRow.objects.using("default").create(
            id=user.tenant_id, name="Tenant", slug=f"tenant-{user.tenant_id}"
        )
        UserRow.objects.using("default").create(
            id=user.id,
            tenant_id=user.tenant_id,
            username=user.username,
            role=user.role,
            password_hash=make_password("secret"),
        )
        session = client.session
        session["user_id"] = str(user.id)
        session.save()
        response = client.get(f"/api/sessions/{task_id}")
        assert response.status_code == 200
        assert response.json()["session"]["run_state"] == "waiting"
        assert response.json()["session"]["waiting_for"] == [{"operation_id": "durable-operation"}]

    @pytest.mark.django_db(databases=["default", "session"])
    def test_persistent_team_facts_do_not_start_an_unrelated_main_run(self) -> None:
        task_id, user = self.make_task()
        events = DjangoEventRepository()
        runtime = RecordingRuntime()
        ReceiveEvent(events).execute(
            EventInput(
                research_task_id=task_id,
                actor_kind="main_assistant",
                actor_id="main",
                type="team.task.created",
                correlation_id="board-task",
                event_id="board-created",
                payload={"task": {"id": "board-task", "status": "ready"}},
            )
        )
        DispatchTaskEvents(events, runtime).execute(task_id)
        assert runtime.requests == []
        assert (
            InboxReceipt.objects.using("session").get(event_id="board-created").status == "received"
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_terminal_board_task_wakes_main_with_actionable_task_content(self) -> None:
        task_id, user = self.make_task()
        events = DjangoEventRepository()
        runtime = RecordingRuntime()
        board_task_id = str(uuid4())
        ReceiveEvent(events).execute(
            EventInput(
                research_task_id=task_id,
                actor_kind="teammate",
                actor_id="teammate:worker",
                type="team.task.completed",
                correlation_id="board-task",
                event_id="board-completed",
                payload={
                    "task": {"id": board_task_id, "title": "调查", "status": "completed"},
                    "task_id": board_task_id,
                    "operation_id": board_task_id,
                    "tool_call_id": "complete-board",
                },
            )
        )
        result = DispatchTaskEvents(events, runtime).execute(task_id)
        assert result.started is True
        request = runtime.requests[0]
        assert request.message is not None
        assert str(request.message.id) == board_task_id
        assert "调查" in request.message.content[0].text
        assert "completed" in request.message.content[0].text

    @pytest.mark.django_db(databases=["default", "session"])
    def test_real_user_input_wins_over_a_board_wakeup_in_the_same_mailbox_batch(self) -> None:
        task_id, user = self.make_task()
        events = DjangoEventRepository()
        runtime = RecordingRuntime()
        board_task_id = str(uuid4())
        ReceiveEvent(events).execute(
            EventInput(
                research_task_id=task_id,
                actor_kind="teammate",
                actor_id="teammate:worker",
                type="team.task.completed",
                correlation_id="board-task",
                event_id="board-before-user",
                payload={
                    "task": {"id": board_task_id, "title": "调查", "status": "completed"},
                    "task_id": board_task_id,
                    "operation_id": board_task_id,
                    "tool_call_id": "complete-board",
                },
            )
        )
        SendMessage(DjangoSessionRepository(), runtime, events=events).execute(
            user, task_id, "保留用户的新要求", "user-after-board"
        )
        DispatchTaskEvents(events, runtime).execute(task_id)
        request = runtime.requests[-1]
        assert request.message is not None
        assert request.message.content[0].text == "保留用户的新要求"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_same_user_idempotency_key_is_scoped_to_each_research_task(self) -> None:
        first_task, user = self.make_task()
        second_task = uuid4()
        Session.objects.using("session").create(
            id=second_task,
            tenant_id=user.tenant_id,
            user_id=user.id,
            kind="research_task",
            status="active",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        runtime = RecordingRuntime()
        events = DjangoEventRepository()
        send = SendMessage(DjangoSessionRepository(), runtime, events=events)
        first, first_run = send.execute(user, first_task, "第一项任务", "shared-client-key")
        second, second_run = send.execute(user, second_task, "第二项任务", "shared-client-key")
        assert first.session_id == first_task
        assert second.session_id == second_task
        assert first_run != second_run
        assert len(runtime.requests) == 2
        assert (
            InboxReceipt.objects.using("session")
            .filter(task_id__in=[first_task, second_task], status="processed")
            .count()
            == 2
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_wait_marker_is_not_retried_as_a_main_run_and_completion_closes_it(self) -> None:
        task_id, user = self.make_task()
        runtime = RecordingRuntime()
        events = DjangoEventRepository()
        _message, run_id = SendMessage(DjangoSessionRepository(), runtime, events=events).execute(
            user, task_id, "异步核验", "wait-marker-user"
        )
        waiting = EventInput(
            research_task_id=task_id,
            actor_kind="mcp",
            actor_id="properties",
            type="main.wait_requested",
            correlation_id=run_id,
            event_id="wait-marker-1",
            payload={"run_id": run_id, "operation_ids": ["operation-1"]},
        )
        events.wait_for_operations(task_id, run_id, waiting)
        marker = TaskEventOutbox.objects.using("session").get(
            event_type="main.wait_requested", payload__event_id="wait-marker-1"
        )

        assert events.publish_pending(runtime) == 0
        assert len(runtime.requests) == 1
        marker.refresh_from_db()
        assert marker.published_at is None
        assert marker.attempts == 0

        ReceiveEvent(events).execute(
            EventInput(
                research_task_id=task_id,
                actor_kind="mcp",
                actor_id="properties",
                type="mcp.operation.completed",
                correlation_id="operation-1",
                event_id="wait-completed-1",
                payload={
                    "operation_id": "operation-1",
                    "tool_call_id": "call-1",
                    "tool_name": "compute_properties",
                    "output": {"ok": True},
                },
            )
        )
        DispatchTaskEvents(events, runtime).execute(task_id)

        marker.refresh_from_db()
        assert marker.published_at is not None
        assert len(runtime.requests) == 2
        assert runtime.requests[-1].wakeups[0].operation_id == "operation-1"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_collaboration_creation_fact_is_acknowledged_without_starting_a_main_run(self) -> None:
        task_id, user = self.make_task()
        task = Session.objects.using("session").get(id=task_id)
        teammate = DjangoTeammateRepository().create(
            CollaborationScope(task.tenant_id, task.user_id, task_id, "member"),
            CreateTeammateInput(
                name="recovery-observer",
                task="observe recovery",
                tools=["search_compounds"],
                idempotency_key="creation-fact",
            ),
            allowed_tools=("search_compounds",),
        )

        receipt = InboxReceipt.objects.using("session").get(
            event_id=f"teammate-created:{teammate.identity.id}"
        )
        assert receipt.status == "processed"
        assert receipt.processed_at is not None
        assert Session.objects.using("session").get(id=task_id).run_state == "idle"

    @pytest.mark.django_db(transaction=True, databases=["default", "session"])
    def test_relay_and_api_race_on_one_pending_outbox_row_delivers_once(self) -> None:
        task_id, user = self.make_task()
        run_id = "run-outbox-race"
        DjangoSessionRepository().claim_run(
            user.tenant_id, task_id, datetime.now(UTC), run_id=run_id
        )
        request = RuntimeRunRequest(
            session_id=task_id,
            tenant_id=user.tenant_id,
            user_id=user.id,
            session_kind="research_task",
            request_id="request-outbox-race",
            run_id=run_id,
        )
        TaskEventOutbox.objects.using("session").create(
            id=uuid4(),
            tenant_id=user.tenant_id,
            task_id=task_id,
            event_type="main.run.requested",
            idempotency_key=f"main-run:{run_id}",
            payload={"run_id": run_id, "request": request.model_dump(mode="json")},
            created_at=datetime.now(UTC),
        )
        runtime = BlockingRuntime()
        events = DjangoEventRepository()
        read_outbox = Event()
        original_outbox_for_run = events.outbox_for_run

        def observed_outbox_for_run(run_id_arg: str):
            row = original_outbox_for_run(run_id_arg)
            read_outbox.set()
            return row

        events.outbox_for_run = observed_outbox_for_run

        def relay():
            try:
                return events.publish_pending(runtime)
            finally:
                connections.close_all()

        def api():
            try:
                return DispatchTaskEvents(events, runtime).execute(task_id, run_id)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            relay_future = pool.submit(relay)
            assert runtime.entered.wait(timeout=10)
            api_future = pool.submit(api)
            assert read_outbox.wait(timeout=10)
            # The API dispatcher has read the still-unpublished row and now tries
            # to deliver while the relay holds the delivery lock.
            time.sleep(0.1)
            runtime.release.set()
            relayed = relay_future.result(timeout=10)
            result = api_future.result(timeout=10)

        assert relayed == 1
        assert result.run_id == run_id
        assert result.started is True
        assert [item.run_id for item in runtime.requests] == [run_id]
        row = TaskEventOutbox.objects.using("session").get(idempotency_key=f"main-run:{run_id}")
        assert row.published_at is not None
