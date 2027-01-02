from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from adapter.db.collaboration_dispatch import DjangoTeammateDispatcher
from adapter.db.confirmation_repository import DjangoConfirmationRepository
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import (
    InboxReceipt,
    InterruptResume,
    ReviewConfirmation,
    Session,
    TaskEvent,
    TaskEventOutbox,
    Teammate,
)
from adapter.events.task_events import TaskEventProjection
from application.collaboration.dispatch import DispatchTeammateRuns
from application.events.model import DispatchDecision, EventInput
from application.events.use_case import ReceiveEvent
from application.identity.model import User as DomainUser
from application.session.confirmation import (
    ConfirmationConflict,
    ConfirmationDecision,
    ConfirmationRequest,
)
from application.session.model import InterruptNotPending, SessionForbidden
from application.session.use_case import ResumeInterrupt
from django.test import Client
from sextans.contracts import InterruptAction, SSEEvent, SSEEventType
from testsupport.rbac_fixtures import tenants, users


class RecordingRuntime:
    def __init__(self) -> None:
        self.requests = []
        self.resumes = []

    def start_run(self, request):
        if request.resume is not None and any(
            existing.resume is not None
            and existing.resume.interrupt_id == request.resume.interrupt_id
            and existing.run_id != request.run_id
            for existing in self.requests
        ):
            raise AssertionError("a published confirmation must not be dispatched again")
        self.requests.append(request)
        return request.run_id

    def resume(self, request, idempotency_key):
        self.resumes.append((request, idempotency_key))
        return request.run_id


class NoOrdinaryTurn:
    def start_teammate(self, request):
        raise AssertionError("queued work must not overtake the authorized resume")


class Outage:
    def start_run(self, request):
        raise AssertionError("teammate confirmation must not claim a main run")

    def resume(self, request, idempotency_key):
        raise RuntimeError("runtime unavailable")


class TestConfirmationSafety:
    @pytest.fixture
    def pending_confirmation(self, db):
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
    def test_public_confirmation_reuses_authoritative_actor_and_decision(
        self, pending_confirmation
    ) -> None:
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
        self,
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
        owner = DomainUser(
            id=owner.id, tenant_id=tenant.id, username=owner.username, role=owner.role
        )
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
        self,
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
    def test_cancelled_teammate_cannot_be_resumed(self, pending_confirmation) -> None:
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
        repository = DjangoConfirmationRepository()
        assert repository.list_pending(gate.session_id) == []
        assert repository.find_pending(gate.session_id, gate.actor_id) is None

    @pytest.mark.django_db(databases=["default", "session"])
    def test_teammate_rejection_does_not_claim_main_wait_or_swallow_next_message(
        self,
        pending_confirmation,
    ) -> None:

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

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize("released", [False, True])
    def test_unknown_gate_cannot_replace_pending_main_confirmation(
        self, pending_confirmation, released: bool
    ) -> None:
        owner, gate = pending_confirmation
        Session.objects.using("session").filter(id=gate.session_id).update(
            run_state="interrupted", active_run_id=gate.run_id
        )
        ReviewConfirmation.objects.using("session").filter(id=gate.id).update(
            actor_kind="main_assistant", actor_id="main"
        )
        events = DjangoEventRepository()
        if released:
            self.complete_gate_turn(events, gate, gate.run_id)
        runtime = RecordingRuntime()
        resume = ResumeInterrupt(
            DjangoSessionRepository(),
            runtime,
            events=events,
            confirmations=DjangoConfirmationRepository(),
        )
        with pytest.raises(InterruptNotPending):
            resume.execute(owner, gate.session_id, "unknown", "confirm", None, "unknown", "req")
        assert not events.list_pending_outbox()
        assert not runtime.requests

    @staticmethod
    def complete_gate_turn(events, gate, run_id: str) -> None:
        event = SSEEvent(
            id=f"completed-{run_id}",
            type=SSEEventType.RUN_COMPLETED,
            session_id=str(gate.session_id),
            data={"run_id": run_id, "status": "waiting", "actor_kind": "main_assistant"},
            created_at=datetime.now(UTC),
        )
        TaskEventProjection(events).handle(event)
        assert Session.objects.using("session").get(id=gate.session_id).active_run_id is None

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize("released", [False, True])
    def test_old_main_confirmation_cannot_resume_a_new_interrupted_run(
        self, pending_confirmation, released: bool
    ) -> None:
        owner, gate = pending_confirmation
        Session.objects.using("session").filter(id=gate.session_id).update(
            run_state="interrupted", active_run_id="new-interrupted-run"
        )
        ReviewConfirmation.objects.using("session").filter(id=gate.id).update(
            actor_kind="main_assistant", actor_id="main"
        )
        runtime = RecordingRuntime()
        events = DjangoEventRepository()
        if released:
            self.complete_gate_turn(events, gate, "new-interrupted-run")
        original_events = events.events_for_task(gate.session_id)
        sessions = DjangoSessionRepository()
        resume = ResumeInterrupt(
            sessions, runtime, events=events, confirmations=DjangoConfirmationRepository()
        )
        with pytest.raises(ConfirmationConflict):
            resume.execute(owner, gate.session_id, gate.interrupt_id, "confirm", None, "key", "req")
        gate.refresh_from_db(using="session")
        assert gate.status == "pending"
        current = sessions.get(owner.tenant_id, gate.session_id)
        assert current.active_run_id == (None if released else "new-interrupted-run")
        assert current.run_state == "interrupted"
        assert events.events_for_task(gate.session_id) == original_events
        assert not events.list_pending_outbox()
        assert runtime.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize("released", [False, True])
    def test_main_assistant_confirmation_and_idempotent_replay(
        self, pending_confirmation, released: bool
    ) -> None:

        owner, gate = pending_confirmation
        Session.objects.using("session").filter(id=gate.session_id).update(
            run_state="interrupted", active_run_id=gate.run_id
        )
        ReviewConfirmation.objects.using("session").filter(id=gate.id).update(
            actor_kind="main_assistant", actor_id="main", interrupt_id="gate-main"
        )
        gate.refresh_from_db(using="session")
        if released:
            self.complete_gate_turn(DjangoEventRepository(), gate, gate.run_id)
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
            "gate-main",
            "confirm",
            None,
            "main-confirmation-key",
            "request-main",
            expected_version=1,
        )
        # A new gate may already be pending by the time the client repeats the
        # original request. That gate must not turn this replay into a new run.
        Session.objects.using("session").filter(id=gate.session_id).update(
            run_state="interrupted", active_run_id="next-gate-run"
        )
        replay = use_case.execute(
            owner,
            gate.session_id,
            "gate-main",
            "confirm",
            None,
            "main-confirmation-key",
            "request-retry",
            expected_version=1,
        )
        assert replay == first
        gate.refresh_from_db(using="session")
        receipt = InterruptResume.objects.using("session").get(
            session_id=gate.session_id, idempotency_key="main-confirmation-key"
        )
        assert gate.status == "decided"
        assert gate.actor_kind == "main_assistant" and gate.actor_id == "main"
        assert gate.resume_run_id == receipt.run_id == first
        assert gate.decision["idempotency_key"] == "main-confirmation-key"
        outbox = TaskEventOutbox.objects.using("session").get(idempotency_key=f"main-run:{first}")
        assert outbox.published_at is not None
        assert outbox.payload["request"]["resume"]["actor_id"] == "main"
        assert runtime.resumes == []
        assert len(runtime.requests) == 1
        assert runtime.requests[0].resume.actor_id == "main"
        assert runtime.requests[0].resume.idempotency_key == "main-confirmation-key"
        confirmation = runtime.requests[0].resume.confirmation
        assert confirmation is not None
        assert confirmation.confirmation_id == gate.id
        assert confirmation.confirmation_version == 1
        assert confirmation.resolved_version == 2
        assert confirmation.decided_by == owner.id
        assert confirmation.original_run_id == gate.run_id
        assert confirmation.tool_call_ids == ["dangerous-call"]
        assert outbox.payload["request"]["resume"]["confirmation"]["confirmation_id"] == str(
            gate.id
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_deferred_confirmation_only_exempts_a_goal_held_dispatch(
        self, pending_confirmation
    ) -> None:
        owner, gate = pending_confirmation
        Session.objects.using("session").filter(id=gate.session_id).update(
            run_state="interrupted", active_run_id=gate.run_id
        )
        ReviewConfirmation.objects.using("session").filter(id=gate.id).update(
            actor_kind="main_assistant", actor_id="main"
        )
        request = ConfirmationRequest(
            session_id=gate.session_id,
            tenant_id=gate.tenant_id,
            user_id=owner.id,
            expected_version=1,
            decision=ConfirmationDecision(
                action="confirm",
                response={"action": "confirm"},
                idempotency_key="gate-decision",
            ),
        )
        mismatched = SimpleNamespace(
            resume=SimpleNamespace(interrupt_id="another-gate", idempotency_key="gate-decision")
        )
        repository = DjangoConfirmationRepository()
        mismatched_dispatch = DispatchDecision(
            run_id="wrong", request=mismatched, goal_held=True
        )
        with (
            pytest.raises(ConfirmationConflict),
            patch.object(DjangoEventRepository, "dispatch", return_value=mismatched_dispatch),
        ):
            repository.decide(gate.interrupt_id, request, datetime.now(UTC))
        for decision in (
            DispatchDecision(run_id="none"),
            DispatchDecision(run_id="held-without-gate", request=None, goal_held=False),
        ):
            with (
                pytest.raises(ConfirmationConflict),
                patch.object(DjangoEventRepository, "dispatch", return_value=decision),
            ):
                repository.decide(gate.interrupt_id, request, datetime.now(UTC))
        deferred = DispatchDecision(run_id="held", request=None, goal_held=True)
        with patch.object(DjangoEventRepository, "dispatch", return_value=deferred):
            decided = repository.decide(gate.interrupt_id, request, datetime.now(UTC))
        assert decided.status == "decided"

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_cross_task_confirmation_url_cannot_trigger_side_effects(self, settings) -> None:

        tenant = tenants.create()
        owner = users.create(tenant=tenant, role="member")
        other_task = uuid4()
        now = datetime.now(UTC)
        Session.objects.using("session").create(
            id=other_task,
            tenant_id=tenant.id,
            user_id=owner.id,
            kind="research_task",
            status="active",
            run_state="idle",
            created_at=now,
            updated_at=now,
        )
        target_task = uuid4()
        Session.objects.using("session").create(
            id=target_task,
            tenant_id=tenant.id,
            user_id=owner.id,
            kind="research_task",
            status="active",
            run_state="interrupted",
            active_run_id="original-run",
            created_at=now,
            updated_at=now,
        )
        gate = ReviewConfirmation.objects.using("session").create(
            id=uuid4(),
            tenant_id=tenant.id,
            session_id=target_task,
            interrupt_id="gate-other-task",
            actor_kind="main_assistant",
            actor_id="main",
            run_id="original-run",
            user_id=owner.id,
            reviews=[{"tool_call_id": "dangerous-call", "tool_name": "search_compounds"}],
            created_at=now,
            updated_at=now,
        )
        client = Client()
        users.login(client, owner)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            response = client.post(
                f"/api/sessions/{other_task}/interrupts/{gate.interrupt_id}/resume",
                data=json.dumps({"action": "confirm", "expected_version": 1}),
                content_type="application/json",
                HTTP_IDEMPOTENCY_KEY="cross-task-key",
            )
        assert response.status_code == 404
        assert response.json()["code"] == "NOT_FOUND"
        gateway.return_value.start_run.assert_not_called()
        gateway.return_value.resume.assert_not_called()
        gate.refresh_from_db(using="session")
        assert gate.status == "pending"
        assert gate.version == 1
        assert gate.decided_by is None
        assert gate.resume_run_id is None
        assert (
            not InterruptResume.objects.using("session")
            .filter(session_id__in=[target_task, other_task])
            .exists()
        )
        assert (
            not InterruptResume.objects.using("session")
            .filter(idempotency_key="cross-task-key")
            .exists()
        )
        assert TaskEvent.objects.using("session").filter(task_id=other_task).count() == 0
        assert TaskEventOutbox.objects.using("session").filter(task_id=other_task).count() == 0
        assert not InboxReceipt.objects.using("session").filter(task_id=other_task).exists()
        assert not TaskEventOutbox.objects.using("session").filter(task_id=target_task).exists()
