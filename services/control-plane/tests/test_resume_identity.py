from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import InterruptResume, ReviewConfirmation, TaskEventOutbox
from adapter.db.session.models import Session as SessionRow
from application.events.model import EventInput
from application.session.model import Session
from django.db import connections
from django.test import Client
from testsupport.confirmation_fixtures import confirmations
from testsupport.rbac_fixtures import tenants, users


@pytest.mark.django_db(databases=["default", "session"])
class TestResumeIdentity:
    @staticmethod
    def interrupted(owner, gate=None):
        repo = DjangoSessionRepository()
        now = datetime.now(UTC)
        task = Session.create(tenant_id=owner.tenant_id, user_id=owner.id, title="确认", now=now)
        repo.add(task)
        repo.claim_run(owner.tenant_id, task.id, now, run_id="original")
        repo.set_run_state(
            owner.tenant_id,
            task.id,
            "interrupted",
            now,
            expected_active_run_id="original",
            expected_states=("running",),
        )
        if gate:
            confirmations.main(task.id, gate)
        return task

    @staticmethod
    def decide(client, task, gate, body, key="decision"):
        return client.post(
            f"/api/sessions/{task.id}/interrupts/{gate}/resume",
            data=body,
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=key,
        )

    @pytest.mark.parametrize(
        ("gate", "retry"),
        [
            ("gate-b", {"action": "edit", "args": {"limit": 5, "name": "A"}}),
            ("gate-a", {"action": "reject"}),
            ("gate-a", {"action": "edit", "args": {"name": "A", "limit": 6}}),
            ("gate-a", {"action": "edit", "edits": {"call": {"limit": 5}}}),
        ],
    )
    def test_receipt_cannot_authorize_a_different_request(self, gate, retry):
        owner = users.create("member", tenants.create())
        task = self.interrupted(owner, "gate-a")
        client = Client()
        users.login(client, owner)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            runtime = gateway.return_value
            runtime.start_run.side_effect = lambda request: request.run_id
            first = self.decide(
                client, task, "gate-a", {"action": "edit", "args": {"limit": 5, "name": "A"}}
            )
            assert first.status_code == 202
            replay = self.decide(
                client, task, "gate-a", {"action": "edit", "args": {"name": "A", "limit": 5}}
            )
            assert replay.status_code == 202
            assert replay.json() == first.json()
            conflict = self.decide(client, task, gate, retry)
            assert conflict.status_code == 409
            assert conflict.json()["code"] == "CONFLICT"
            assert runtime.start_run.call_count == 1

    def test_legacy_receipt_requires_immutable_proof_of_the_original_request(self):
        owner = users.create("member", tenants.create())
        task = self.interrupted(owner)
        client = Client()
        users.login(client, owner)
        InterruptResume.objects.using("session").create(
            tenant_id=owner.tenant_id,
            session_id=task.id,
            interrupt_id="legacy",
            idempotency_key="decision",
            run_id="already-accepted",
            created_at=datetime.now(UTC),
        )
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            body = {"action": "confirm"}
            assert self.decide(client, task, "legacy", body).status_code == 409
            DjangoEventRepository().receive(
                EventInput(
                    research_task_id=task.id,
                    actor_kind="user",
                    actor_id=str(owner.id),
                    type="interrupt.confirmed",
                    correlation_id="legacy",
                    event_id="interrupt:decision",
                    payload={"response": body, "interrupt_id": "legacy"},
                )
            )
            assert self.decide(client, task, "legacy", body).json() == {
                "run_id": "already-accepted"
            }
            assert self.decide(client, task, "legacy", {"action": "reject"}).status_code == 409
            assert not gateway.return_value.start_run.called

    def test_unknown_interrupt_cannot_bypass_an_unresolved_confirmation(self):
        owner = users.create("member", tenants.create())
        task = self.interrupted(owner)
        ReviewConfirmation.objects.using("session").create(
            tenant_id=owner.tenant_id,
            session_id=task.id,
            user_id=owner.id,
            interrupt_id="real-gate",
            run_id="original",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        client = Client()
        users.login(client, owner)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            conflict = self.decide(client, task, "other-gate", {"action": "confirm"})
            assert conflict.status_code == 409
            latest = client.get(f"/api/sessions/{task.id}").json()["session"]
            assert latest["run_state"] == "interrupted"
            assert not gateway.return_value.start_run.called
            accepted = self.decide(client, task, "real-gate", {"action": "reject"})
            assert accepted.status_code == 202
            assert gateway.return_value.start_run.call_count == 1

    def test_same_key_in_two_tasks_has_independent_decisions(self):
        owner = users.create("member", tenants.create())
        client = Client()
        users.login(client, owner)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            runtime = gateway.return_value
            runtime.start_run.side_effect = lambda request: request.run_id
            first = self.decide(client, self.interrupted(owner, "a"), "a", {"action": "confirm"})
            second = self.decide(client, self.interrupted(owner, "b"), "b", {"action": "reject"})
            assert first.status_code == second.status_code == 202
            assert first.json()["run_id"] != second.json()["run_id"]
            gates = [call.args[0].resume.interrupt_id for call in runtime.start_run.call_args_list]
            assert gates == ["a", "b"]

    @pytest.mark.parametrize("gate_run", [None, "earlier"])
    @pytest.mark.parametrize("version", [{}, {"expected_version": 1}])
    def test_missing_or_superseded_gate_never_falls_back_to_legacy(self, gate_run, version):
        owner = users.create("member", tenants.create())
        task = self.interrupted(owner)
        if gate_run:
            ReviewConfirmation.objects.using("session").create(
                tenant_id=owner.tenant_id,
                session_id=task.id,
                user_id=owner.id,
                interrupt_id="stale",
                run_id=gate_run,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        client = Client()
        users.login(client, owner)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            result = self.decide(client, task, "stale", {"action": "confirm", **version})
            assert result.status_code == 409
            assert not gateway.return_value.start_run.called
            latest = client.get(f"/api/sessions/{task.id}").json()["session"]
            assert latest["run_state"] == "interrupted"
            response = client.get(f"/api/sessions/{task.id}/confirmations")
            assert response.json()["confirmations"] == []

    @pytest.mark.parametrize("legacy", [True, False])
    def test_released_owner_takes_precedence_over_a_late_gate_from_an_older_run(self, legacy):
        owner = users.create("member", tenants.create())
        task = self.interrupted(owner, "current")
        if legacy:
            # Before release notifications, the dispatch Outbox recorded the owner.
            TaskEventOutbox.objects.using("session").create(
                id=uuid4(),
                tenant_id=owner.tenant_id,
                task_id=task.id,
                event_type="main.run.requested",
                idempotency_key="main-run:original",
                payload={"run_id": "original", "request": {"resume": None}},
                created_at=datetime.now(UTC),
                published_at=datetime.now(UTC),
            )
            SessionRow.objects.using("session").filter(id=task.id).update(active_run_id=None)
        else:
            DjangoEventRepository().release_run(task.id, "original")
        ReviewConfirmation.objects.using("session").create(
            tenant_id=owner.tenant_id,
            session_id=task.id,
            user_id=owner.id,
            interrupt_id="late",
            run_id="previous",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        client = Client()
        users.login(client, owner)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            url = f"/api/sessions/{task.id}/confirmations"
            assert [c["interrupt_id"] for c in client.get(url).json()["confirmations"]] == [
                "current"
            ]
            assert self.decide(client, task, "late", {"action": "confirm"}).status_code == 409
            assert self.decide(client, task, "current", {"action": "reject"}).status_code == 202
            assert gateway.return_value.start_run.call_count == 1

    def test_cancelled_main_gate_is_not_offered_after_a_conflict(self):
        owner = users.create("member", tenants.create())
        task = self.interrupted(owner)
        ReviewConfirmation.objects.using("session").create(
            tenant_id=owner.tenant_id,
            session_id=task.id,
            user_id=owner.id,
            interrupt_id="stopped",
            run_id="original",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        client = Client()
        users.login(client, owner)
        url = f"/api/sessions/{task.id}/confirmations"
        assert len(client.get(url).json()["confirmations"]) == 1
        DjangoSessionRepository().set_run_state(
            owner.tenant_id,
            task.id,
            "cancelled",
            datetime.now(UTC),
            expected_active_run_id="original",
            expected_states=("interrupted",),
        )
        result = self.decide(client, task, "stopped", {"action": "confirm"})
        assert result.status_code == 409
        assert client.get(url).json()["confirmations"] == []

    @pytest.mark.django_db(transaction=True, databases=["default", "session"])
    @pytest.mark.parametrize("other", ["confirm", "reject"])
    def test_racing_tabs_share_only_identical_results(self, other):
        owner = users.create("member", tenants.create())
        gate = f"gate-{owner.id}"
        task = self.interrupted(owner, gate)
        barrier = Barrier(2)

        def submit(action):
            try:
                client = Client()
                users.login(client, owner)
                barrier.wait(timeout=10)
                return self.decide(client, task, gate, {"action": action})
            finally:
                connections.close_all()

        with (
            patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            gateway.return_value.start_run.side_effect = lambda request: request.run_id
            responses = list(pool.map(submit, ["confirm", other]))
            statuses = sorted(response.status_code for response in responses)
            if other == "confirm":
                assert statuses == [202, 202], [r.content for r in responses]
                assert responses[0].json() == responses[1].json()
            else:
                assert statuses == [202, 409], [r.content for r in responses]
            assert gateway.return_value.start_run.call_count == 1
