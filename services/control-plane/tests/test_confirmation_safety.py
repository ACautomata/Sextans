from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.confirmation_repository import DjangoConfirmationRepository
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import ReviewConfirmation, Session, TaskEventOutbox, Teammate
from application.identity.model import User as DomainUser
from application.session.model import SessionForbidden
from application.session.use_case import ResumeInterrupt
from sextans_contracts import InterruptAction
from testsupport.rbac_fixtures import tenants, users


class RecordingRuntime:
    def __init__(self) -> None:
        self.requests = []
        self.resumes = []

    def start_run(self, request):
        self.requests.append(request)
        return request.run_id

    def resume(self, request, idempotency_key):
        self.resumes.append((request, idempotency_key))
        return request.run_id


@pytest.fixture
def pending_confirmation(db):
    tenant = tenants.create()
    owner = users.create(tenant=tenant, role="member")
    teammate_id = uuid4()
    task_id = uuid4()
    Session.objects.using("session").create(
        id=task_id,
        tenant_id=tenant.id,
        user_id=owner.id,
        kind="research_task",
        status="active",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    Teammate.objects.using("session").create(
        id=teammate_id,
        tenant_id=tenant.id,
        user_id=owner.id,
        task_id=task_id,
        actor_id=f"teammate:{teammate_id}",
        role="member",
        name="调查员",
        assignment="等待确认",
        idempotency_key="worker",
        status="waiting",
        run_id="original-run",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    gate = ReviewConfirmation.objects.using("session").create(
        id=uuid4(),
        tenant_id=tenant.id,
        session_id=task_id,
        interrupt_id="gate-worker",
        actor_kind="teammate",
        actor_id=f"teammate:{teammate_id}",
        run_id="original-run",
        user_id=owner.id,
        reviews=[{"tool_call_id": "dangerous-call", "tool_name": "search_compounds"}],
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    owner = DomainUser(id=owner.id, tenant_id=tenant.id, username=owner.username, role=owner.role)
    return owner, gate


@pytest.mark.django_db(databases=["default", "session"])
def test_public_confirmation_reuses_authoritative_actor_and_decision(pending_confirmation) -> None:
    owner, gate = pending_confirmation
    Session.objects.using("session").filter(id=gate.session_id).update(
        run_state="running", active_run_id="independent-main-run"
    )
    runtime = RecordingRuntime()
    use_case = ResumeInterrupt(
        DjangoSessionRepository(),
        runtime,
        events=DjangoEventRepository(),
        confirmations=DjangoConfirmationRepository(),
    )

    first = use_case.execute(
        owner,
        gate.session_id,
        gate.interrupt_id,
        InterruptAction.CONFIRM.value,
        None,
        "same-request",
        "request-1",
        expected_version=1,
    )
    replay = use_case.execute(
        owner,
        gate.session_id,
        gate.interrupt_id,
        InterruptAction.CONFIRM.value,
        None,
        "same-request",
        "request-retry",
        expected_version=1,
    )

    assert replay == first
    teammate = Teammate.objects.using("session").get(actor_id=gate.actor_id)
    assert teammate.status == "executing"
    assert teammate.run_id == first
    from adapter.db.collaboration_dispatch import DjangoTeammateDispatcher
    from application.collaboration.dispatch import DispatchTeammateRuns

    class NoOrdinaryTurn:
        def start_teammate(self, request):
            raise AssertionError("queued work must not overtake the authorized resume")

    DispatchTeammateRuns(DjangoTeammateDispatcher(), NoOrdinaryTurn()).execute()
    teammate.refresh_from_db(using="session")
    assert teammate.run_id == first
    gate.refresh_from_db(using="session")
    gate.status = "resolved"
    gate.save(using="session", update_fields=["status"])
    Teammate.objects.using("session").filter(actor_id=gate.actor_id).update(status="executing")
    replay_after_resolution = use_case.execute(
        owner,
        gate.session_id,
        gate.interrupt_id,
        InterruptAction.CONFIRM.value,
        None,
        "same-request",
        "request-after-resolution",
        expected_version=1,
    )
    assert replay_after_resolution == first
    assert len(runtime.resumes) == 1
    assert runtime.requests == []
    resume, key = runtime.resumes[0]
    assert key == "same-request"
    assert resume.execution_id == gate.actor_id
    assert resume.actor_id == gate.actor_id
    assert resume.actor_kind == "teammate"
    assert resume.user_id == owner.id
    assert (
        TaskEventOutbox.objects.using("session")
        .get(idempotency_key=f"main-run:{first}")
        .payload["request"]["resume"]["actor_id"]
        == gate.actor_id
    )


@pytest.mark.django_db(databases=["default", "session"])
def test_confirmation_rejects_stale_version_changed_decision_and_unauthorized_roles(
    pending_confirmation,
) -> None:
    owner, gate = pending_confirmation
    runtime = RecordingRuntime()
    use_case = ResumeInterrupt(
        DjangoSessionRepository(),
        runtime,
        events=DjangoEventRepository(),
        confirmations=DjangoConfirmationRepository(),
    )
    tenant = tenants.create()
    Session.objects.using("session").filter(id=gate.session_id).update(tenant_id=tenant.id)
    gate.tenant_id = tenant.id
    gate.save(using="session", update_fields=["tenant_id"])
    Teammate.objects.using("session").filter(actor_id=gate.actor_id).update(tenant_id=tenant.id)
    owner = DomainUser(id=owner.id, tenant_id=tenant.id, username=owner.username, role=owner.role)
    viewer_row = users.create(tenant=tenant, role="viewer")
    other_row = users.create(tenant=tenant, role="member")
    viewer = DomainUser(id=viewer_row.id, tenant_id=tenant.id, username="viewer", role="viewer")
    other = DomainUser(id=other_row.id, tenant_id=tenant.id, username="other", role="member")
    for user in (viewer, other):
        with pytest.raises(SessionForbidden):
            use_case.execute(
                user,
                gate.session_id,
                gate.interrupt_id,
                "confirm",
                None,
                f"forbidden-{user.id}",
                "request",
                expected_version=1,
            )
    with pytest.raises(Exception, match="version"):
        use_case.execute(
            owner,
            gate.session_id,
            gate.interrupt_id,
            "confirm",
            None,
            "stale",
            "request",
            expected_version=0,
        )
    use_case.execute(
        owner,
        gate.session_id,
        gate.interrupt_id,
        "confirm",
        None,
        "decision",
        "request",
        expected_version=1,
    )
    with pytest.raises(Exception, match="differently"):
        use_case.execute(
            owner,
            gate.session_id,
            gate.interrupt_id,
            "reject",
            None,
            "changed",
            "request",
            expected_version=1,
        )
    assert len(runtime.resumes) == 1
    assert runtime.requests == []


@pytest.mark.django_db(databases=["default", "session"])
def test_pending_teammate_confirmation_outbox_recovers_through_actor_resume(
    pending_confirmation,
) -> None:
    owner, gate = pending_confirmation
    runtime = RecordingRuntime()
    use_case = ResumeInterrupt(
        DjangoSessionRepository(),
        runtime,
        events=DjangoEventRepository(),
        confirmations=DjangoConfirmationRepository(),
    )

    class Outage:
        def start_run(self, request):
            raise AssertionError("teammate confirmation must not claim a main run")

        def resume(self, request, idempotency_key):
            raise RuntimeError("runtime unavailable")

    use_case._runtime = Outage()
    with pytest.raises(RuntimeError, match="unavailable"):
        use_case.execute(
            owner,
            gate.session_id,
            gate.interrupt_id,
            "confirm",
            None,
            "recover-confirmation",
            "request-recovery",
            expected_version=1,
        )
    gate.refresh_from_db(using="session")
    assert gate.status == "decided"
    outbox = TaskEventOutbox.objects.using("session").get(
        idempotency_key=f"main-run:{gate.resume_run_id}"
    )
    assert outbox.published_at is None
    assert DjangoEventRepository().publish_pending(runtime) == 1
    assert runtime.requests == []
    assert len(runtime.resumes) == 1
    assert runtime.resumes[0][0].actor_id == gate.actor_id


@pytest.mark.django_db(databases=["default", "session"])
def test_cancelled_teammate_cannot_be_resumed(pending_confirmation) -> None:
    owner, gate = pending_confirmation
    Teammate.objects.using("session").filter(actor_id=gate.actor_id).update(status="cancelled")
    runtime = RecordingRuntime()
    use_case = ResumeInterrupt(
        DjangoSessionRepository(),
        runtime,
        events=DjangoEventRepository(),
        confirmations=DjangoConfirmationRepository(),
    )
    with pytest.raises(Exception, match="no longer pending"):
        use_case.execute(
            owner,
            gate.session_id,
            gate.interrupt_id,
            "confirm",
            None,
            "after-cancel",
            "request",
            expected_version=1,
        )
    gate.refresh_from_db(using="session")
    assert gate.status == "pending"
    assert runtime.requests == []


@pytest.mark.django_db(databases=["default", "session"])
def test_teammate_rejection_does_not_claim_main_wait_or_swallow_next_message(
    pending_confirmation,
) -> None:
    from application.events.model import EventInput
    from application.events.use_case import ReceiveEvent

    owner, gate = pending_confirmation
    Session.objects.using("session").filter(id=gate.session_id).update(
        run_state="waiting", active_run_id=None, waiting_for=[]
    )
    use_case = ResumeInterrupt(
        DjangoSessionRepository(),
        RecordingRuntime(),
        events=DjangoEventRepository(),
        confirmations=DjangoConfirmationRepository(),
    )
    resume_run = use_case.execute(
        owner,
        gate.session_id,
        gate.interrupt_id,
        "reject",
        None,
        "reject-worker",
        "request-reject",
        expected_version=1,
    )
    session = Session.objects.using("session").get(id=gate.session_id)
    assert session.run_state == "waiting"
    assert session.active_run_id is None
    confirmation_outbox = TaskEventOutbox.objects.using("session").get(
        idempotency_key=f"main-run:{resume_run}"
    )
    assert confirmation_outbox.payload["request"]["resume"]["actor_kind"] == "teammate"

    ReceiveEvent(DjangoEventRepository()).execute(
        EventInput(
            research_task_id=gate.session_id,
            actor_kind="user",
            actor_id=str(owner.id),
            type="user.message.received",
            correlation_id="next-message",
            event_id="next-main-message",
            payload={
                "message_id": str(uuid4()),
                "message_seq": 1,
                "content": [{"type": "text", "text": "继续新的工作"}],
            },
        )
    )
    events = DjangoEventRepository()
    Session.objects.using("session").filter(id=gate.session_id).update(
        run_state="running", active_run_id="independent-main-run"
    )
    assert events.dispatch(gate.session_id, "must-not-dispatch").request is None
    from adapter.db.session.models import InboxReceipt

    assert (
        InboxReceipt.objects.using("session")
        .filter(task_id=gate.session_id, event_id="next-main-message", status="received")
        .exists()
    )
    Session.objects.using("session").filter(id=gate.session_id).update(
        run_state="waiting", active_run_id=None
    )
    decision = events.dispatch(gate.session_id, "next-main-run")
    assert decision.request is not None
    assert decision.request.message is not None
    assert decision.request.message.content[0].text == "继续新的工作"
    assert decision.request.resume is None
    session.refresh_from_db(using="session")
    assert session.active_run_id == "next-main-run"
    # The teammate decision remains a durable, independently dispatched receipt,
    # rather than becoming a duplicate main run with an empty user message.
    assert confirmation_outbox.payload["request"]["resume"]["actor_id"] == gate.actor_id
