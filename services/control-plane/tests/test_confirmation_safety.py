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

    def start_run(self, request):
        self.requests.append(request)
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
    owner = DomainUser(
        id=owner.id, tenant_id=tenant.id, username=owner.username, role=owner.role
    )
    return owner, gate


@pytest.mark.django_db(databases=["default", "session"])
def test_public_confirmation_reuses_authoritative_actor_and_decision(pending_confirmation) -> None:
    owner, gate = pending_confirmation
    runtime = RecordingRuntime()
    use_case = ResumeInterrupt(
        DjangoSessionRepository(),
        runtime,
        events=DjangoEventRepository(),
        confirmations=DjangoConfirmationRepository(),
    )

    first = use_case.execute(
        owner, gate.session_id, gate.interrupt_id, InterruptAction.CONFIRM.value,
        None, "same-request", "request-1", expected_version=1,
    )
    replay = use_case.execute(
        owner, gate.session_id, gate.interrupt_id, InterruptAction.CONFIRM.value,
        None, "same-request", "request-retry", expected_version=1,
    )

    assert replay == first
    assert len(runtime.requests) == 1
    resume = runtime.requests[0].resume
    assert resume.execution_id == gate.actor_id
    assert resume.actor_id == gate.actor_id
    assert resume.actor_kind == "teammate"
    assert resume.user_id == owner.id
    assert TaskEventOutbox.objects.using("session").get(
        idempotency_key=f"main-run:{first}"
    ).payload["request"]["resume"]["actor_id"] == gate.actor_id


@pytest.mark.django_db(databases=["default", "session"])
def test_confirmation_rejects_stale_version_changed_decision_and_unauthorized_roles(
    pending_confirmation,
) -> None:
    owner, gate = pending_confirmation
    runtime = RecordingRuntime()
    use_case = ResumeInterrupt(
        DjangoSessionRepository(), runtime,
        events=DjangoEventRepository(), confirmations=DjangoConfirmationRepository(),
    )
    tenant = tenants.create()
    Session.objects.using("session").filter(id=gate.session_id).update(tenant_id=tenant.id)
    gate.tenant_id = tenant.id
    gate.save(using="session", update_fields=["tenant_id"])
    owner = DomainUser(id=owner.id, tenant_id=tenant.id, username=owner.username, role=owner.role)
    viewer_row = users.create(tenant=tenant, role="viewer")
    other_row = users.create(tenant=tenant, role="member")
    viewer = DomainUser(id=viewer_row.id, tenant_id=tenant.id, username="viewer", role="viewer")
    other = DomainUser(id=other_row.id, tenant_id=tenant.id, username="other", role="member")
    for user in (viewer, other):
        with pytest.raises(SessionForbidden):
            use_case.execute(
                user, gate.session_id, gate.interrupt_id, "confirm", None,
                f"forbidden-{user.id}", "request", expected_version=1,
            )
    with pytest.raises(Exception, match="version"):
        use_case.execute(
            owner, gate.session_id, gate.interrupt_id, "confirm", None,
            "stale", "request", expected_version=0,
        )
    use_case.execute(
        owner, gate.session_id, gate.interrupt_id, "confirm", None,
        "decision", "request", expected_version=1,
    )
    with pytest.raises(Exception, match="differently"):
        use_case.execute(
            owner, gate.session_id, gate.interrupt_id, "reject", None,
            "changed", "request", expected_version=1,
        )
    assert len(runtime.requests) == 1
