from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import InboxReceipt, ReviewConfirmation, Session, TaskEventOutbox
from adapter.events.task_events import TaskEventProjection
from application.events.model import EventInput, MainRunPolicy
from application.events.use_case import ReceiveEvent, RelayTaskRuns
from sextans.contracts import SSEEvent, SSEEventType
from testsupport.rbac_fixtures import tenants, users


class FailOutbox:
    def using(self, alias):
        return self

    def create(self, **kwargs):
        raise RuntimeError("commit fails")


class RelayRecordingRuntime:
    def __init__(self) -> None:
        self.requests = []

    def start_run(self, request):
        self.requests.append(request)
        return request.run_id


class TestEventTransactionRecovery:
    @pytest.mark.django_db(databases=["default", "session"])
    def test_run_dispatch_rolls_back_inbox_lease_and_outbox_together(self) -> None:
        task_id = uuid4()
        Session.objects.using("session").create(
            id=task_id,
            tenant_id=uuid4(),
            user_id=uuid4(),
            kind="research_task",
            status="active",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        repository = DjangoEventRepository()
        ReceiveEvent(repository).execute(
            EventInput(
                research_task_id=task_id,
                actor_kind="user",
                actor_id="u",
                type="user.message.received",
                correlation_id="c",
                event_id="event-rollback",
                payload={
                    "message_id": str(uuid4()),
                    "message_seq": 1,
                    "content": [{"type": "text", "text": "继续"}],
                },
            )
        )

        original = TaskEventOutbox.objects
        try:
            TaskEventOutbox.objects = FailOutbox()
            with pytest.raises(RuntimeError):
                repository.dispatch(task_id, "run-rollback")
        finally:
            TaskEventOutbox.objects = original
        assert (
            InboxReceipt.objects.using("session").get(event_id="event-rollback").status
            == "received"
        )
        assert Session.objects.using("session").get(id=task_id).run_state == "idle"
        assert TaskEventOutbox.objects.using("session").count() == 0

    @pytest.mark.django_db(databases=["default", "session"])
    def test_unpublished_outbox_is_relayed_after_commit(self) -> None:
        task_id = uuid4()
        Session.objects.using("session").create(
            id=task_id,
            tenant_id=uuid4(),
            user_id=uuid4(),
            kind="research_task",
            status="active",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        repository = DjangoEventRepository()
        ReceiveEvent(repository).execute(
            EventInput(
                research_task_id=task_id,
                actor_kind="user",
                actor_id="u",
                type="user.message.received",
                correlation_id="c",
                event_id="event-outbox",
                payload={
                    "message_id": str(uuid4()),
                    "message_seq": 1,
                    "content": [{"type": "text", "text": "继续"}],
                },
            )
        )
        repository.dispatch(task_id, "run-recovered")
        assert (
            TaskEventOutbox.objects.using("session")
            .get(idempotency_key="main-run:run-recovered")
            .published_at
            is None
        )

        runtime = RelayRecordingRuntime()
        assert RelayTaskRuns(repository).execute(runtime) == 1
        assert RelayTaskRuns(repository).execute(runtime) == 0
        assert len(runtime.requests) == 1
        assert (
            TaskEventOutbox.objects.using("session")
            .get(idempotency_key="main-run:run-recovered")
            .published_at
            is not None
        )

    def test_main_run_policy_prioritizes_cancel_and_rejection(self) -> None:
        types = [
            "user.message.received",
            "mcp.operation.completed",
            "interrupt.rejected",
            "run.cancel_requested",
        ]
        assert sorted(types, key=MainRunPolicy.priority) == [
            "run.cancel_requested",
            "interrupt.rejected",
            "mcp.operation.completed",
            "user.message.received",
        ]

    @pytest.mark.django_db(databases=["default", "session"])
    def test_durable_main_run_preserves_owner_role_for_collaboration_authorization(self) -> None:

        member = users.create(tenant=tenants.create(), role="member")
        task_id = uuid4()
        Session.objects.using("session").create(
            id=task_id,
            tenant_id=member.tenant_id,
            user_id=member.id,
            kind="research_task",
            status="active",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        repository = DjangoEventRepository()
        ReceiveEvent(repository).execute(
            EventInput(
                research_task_id=task_id,
                actor_kind="user",
                actor_id=str(member.id),
                type="user.message.received",
                correlation_id="collaboration-role",
                payload={
                    "message_id": str(uuid4()),
                    "message_seq": 1,
                    "content": [{"type": "text", "text": "创建协作者"}],
                },
            )
        )
        repository.dispatch(task_id, "run-with-owner-role")

        row = TaskEventOutbox.objects.using("session").get(
            idempotency_key="main-run:run-with-owner-role"
        )
        request = repository.request_for_outbox(row)

        assert request.role == "member"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_interrupt_dispatch_keeps_distinct_decisions_and_binds_actor_checkpoint(self) -> None:

        task_id = uuid4()
        user_id = uuid4()
        Session.objects.using("session").create(
            id=task_id,
            tenant_id=uuid4(),
            user_id=user_id,
            kind="research_task",
            status="active",
            run_state="interrupted",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        ReviewConfirmation.objects.using("session").create(
            id=uuid4(),
            tenant_id=uuid4(),
            session_id=task_id,
            interrupt_id="gate-bound",
            actor_kind="teammate",
            actor_id="teammate:worker",
            run_id="original-run",
            user_id=user_id,
            reviews=[{"tool_call_id": "call-a"}, {"tool_call_id": "call-b"}],
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        ReviewConfirmation.objects.using("session").create(
            id=uuid4(),
            tenant_id=uuid4(),
            session_id=task_id,
            interrupt_id="gate-other",
            actor_kind="main_assistant",
            actor_id="main",
            run_id="main-run",
            user_id=user_id,
            reviews=[{"tool_call_id": "call-c"}],
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        repository = DjangoEventRepository()
        for event_id, interrupt_id, action in [
            ("decision-a", "gate-bound", "reject"),
            ("decision-b", "gate-other", "confirm"),
        ]:
            event = EventInput(
                research_task_id=task_id,
                actor_kind="user",
                actor_id=str(user_id),
                type="interrupt.confirmed" if action == "confirm" else "interrupt.rejected",
                correlation_id=interrupt_id,
                event_id=event_id,
                payload={
                    "interrupt_id": interrupt_id,
                    "idempotency_key": event_id,
                    "response": {"action": action},
                    "decided_by": str(user_id),
                    "actor_kind": "teammate" if interrupt_id == "gate-bound" else "main_assistant",
                    "actor_id": "teammate:worker" if interrupt_id == "gate-bound" else "main",
                    "execution_id": "teammate:worker" if interrupt_id == "gate-bound" else None,
                    "run_id": "original-run" if interrupt_id == "gate-bound" else "main-run",
                    "tool_call_ids": ["call-a", "call-b"],
                },
            )
            ReceiveEvent(repository).execute(event)
            if interrupt_id == "gate-bound":
                repository.dispatch_confirmation(task_id, "actor-bound", event)
        repository.dispatch(task_id, "run-bound")
        request = repository.request_for_outbox(
            TaskEventOutbox.objects.using("session").get(idempotency_key="main-run:run-bound")
        )
        assert request.resume is not None
        assert request.resume.interrupt_id == "gate-other"
        assert request.resume.execution_id is None
        assert request.resume.actor_id == "main"
        assert request.resume.response.action == "confirm"
        actor_request = repository.request_for_outbox(
            TaskEventOutbox.objects.using("session").get(idempotency_key="main-run:actor-bound")
        )
        assert actor_request.resume is not None
        assert actor_request.resume.interrupt_id == "gate-bound"
        assert actor_request.resume.execution_id == "teammate:worker"
        assert actor_request.resume.actor_id == "teammate:worker"
        assert actor_request.resume.response.action == "reject"
        teammate_receipt = InboxReceipt.objects.using("session").get(event_id="decision-a")
        assert teammate_receipt.status == "processed"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_run_completed_releases_only_its_own_interrupted_lease(self) -> None:

        task_id = uuid4()
        tenant_id = uuid4()
        Session.objects.using("session").create(
            id=task_id,
            tenant_id=tenant_id,
            user_id=uuid4(),
            kind="research_task",
            status="active",
            run_state="interrupted",
            active_run_id="gate-run",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        projection = TaskEventProjection(DjangoEventRepository())
        event = SSEEvent(
            id="gate-turn-ended",
            type=SSEEventType.RUN_COMPLETED,
            session_id=str(task_id),
            data={"run_id": "gate-run", "status": "waiting", "actor_kind": "main_assistant"},
            created_at=datetime.now(UTC),
        )
        projection.handle(event)
        task = Session.objects.using("session").get(id=task_id)
        assert task.run_state == "interrupted"
        assert task.active_run_id is None
        Session.objects.using("session").filter(id=task_id).update(
            run_state="running", active_run_id="next-gate-run"
        )
        projection.handle(event)
        task.refresh_from_db()
        assert task.active_run_id == "next-gate-run"
        assert task.run_state == "running"
