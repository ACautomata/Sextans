from __future__ import annotations

from uuid import uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import InboxReceipt, Session, TaskEventOutbox
from application.events.model import EventInput, MainRunPolicy
from application.events.use_case import ReceiveEvent, RelayTaskRuns


@pytest.mark.django_db(databases=["default", "session"])
def test_run_dispatch_rolls_back_inbox_lease_and_outbox_together() -> None:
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

    class FailOutbox:
        def using(self, alias):
            return self

        def create(self, **kwargs):
            raise RuntimeError("commit fails")

    original = TaskEventOutbox.objects
    try:
        TaskEventOutbox.objects = FailOutbox()
        with pytest.raises(RuntimeError):
            repository.dispatch(task_id, "run-rollback")
    finally:
        TaskEventOutbox.objects = original
    assert InboxReceipt.objects.using("session").get(event_id="event-rollback").status == "received"
    assert Session.objects.using("session").get(id=task_id).run_state == "idle"
    assert TaskEventOutbox.objects.using("session").count() == 0


@pytest.mark.django_db(databases=["default", "session"])
def test_unpublished_outbox_is_relayed_after_commit() -> None:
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

    class Runtime:
        def __init__(self):
            self.requests = []

        def start_run(self, request):
            self.requests.append(request)
            return request.run_id

    runtime = Runtime()
    assert RelayTaskRuns(repository).execute(runtime) == 1
    assert RelayTaskRuns(repository).execute(runtime) == 0
    assert len(runtime.requests) == 1
    assert (
        TaskEventOutbox.objects.using("session")
        .get(idempotency_key="main-run:run-recovered")
        .published_at
        is not None
    )


def test_main_run_policy_prioritizes_cancel_and_rejection() -> None:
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
def test_durable_main_run_preserves_owner_role_for_collaboration_authorization() -> None:
    from testsupport.rbac_fixtures import tenants, users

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
