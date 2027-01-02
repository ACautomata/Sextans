from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import jwt
import pytest
from adapter.db.collaboration_dispatch import DjangoTeammateDispatcher
from adapter.db.confirmation_repository import DjangoConfirmationRepository
from adapter.db.session.models import Goal
from adapter.events.consumer import EventConsumer
from adapter.tasks import ControlPlaneTasks
from application.collaboration.dispatch import DispatchTeammateRuns
from application.session.confirmation import ConfirmationDecision, ConfirmationRequest
from django.conf import settings
from django.test import Client
from rest_framework.test import APIClient
from sextans.common import InternalToken, Uuid7
from sextans.contracts import SSEEvent, SSEEventType
from test_collaboration_api import TestCollaborationApi as CollaborationFixtures
from testsupport.rbac_fixtures import tenants, users
from testsupport.runtime_fixtures import RecordingRuntimeGateway


@pytest.mark.django_db(databases=["default", "session"])
class TestGoalTeammateTeardown:
    @pytest.fixture(autouse=True)
    def context(self, monkeypatch):
        self.owner = users.create(tenant=tenants.create())
        self.client = Client()
        users.login(self.client, self.owner)
        self.collaboration = CollaborationFixtures()
        session = self.client.post("/api/sessions", {}, content_type="application/json").json()
        self.task_id = session["session"]["id"]
        self.goals_url = f"/api/sessions/{self.task_id}/goals"
        self.runtime = RecordingRuntimeGateway()
        monkeypatch.setattr("adapter.tasks.HttpAgentRuntimeGateway", lambda: self.runtime)
        monkeypatch.setattr("adapter.web.views.HttpAgentRuntimeGateway", lambda: self.runtime)

    def create_goal(self, objective="比较候选", task_id=None, client=None):
        url = f"/api/sessions/{task_id or self.task_id}/goals"
        response = (client or self.client).post(
            url,
            {"objective": objective, "request_id": str(uuid4())},
            content_type="application/json",
        )
        assert response.status_code == 201, response.content
        return response.json()["goal"]

    def create_teammate(self, key, task_id=None):
        response = self.collaboration.call_create(
            task_id or self.task_id, self.owner.tenant_id, self.owner.id, key=key
        )
        assert response.status_code == 202, response.content
        return response.json()["teammate"]

    def statuses(self, task_id=None, client=None):
        response = (client or self.client).get(
            f"/api/sessions/{task_id or self.task_id}/teammates"
        )
        assert response.status_code == 200, response.content
        return {item["id"]: item["status"] for item in response.json()["teammates"]}

    def cancel_goal(self, goal_id, task_id=None, client=None):
        response = (client or self.client).post(
            f"/api/sessions/{task_id or self.task_id}/goals/{goal_id}/cancel"
        )
        assert response.status_code == 200, response.content
        return response.json()["goal"]

    def dispatch_teammates(self):
        return DispatchTeammateRuns(DjangoTeammateDispatcher(), self.runtime).execute()

    def periodic(self):
        return ControlPlaneTasks().dispatch_research_task_events_once()

    def start_main_run(self, goal):
        before = len(self.runtime.runs)
        self.periodic()
        started = [
            request
            for request in self.runtime.runs[before:]
            if request.goal and request.goal["id"] == goal["id"]
        ]
        assert len(started) == 1
        return started[0].run_id

    def internal_client(self):
        token = jwt.encode(
            {
                "tenant_id": str(self.owner.tenant_id),
                "user_id": str(self.owner.id),
                "request_id": "board-test",
                "scope": "mcp:collaboration",
                "actor_kind": "main_assistant",
                "actor_id": "main",
                "role": "member",
                "allowed_tools": ["create_team_task"],
                "session_id": self.task_id,
                "exp": 4_000_000_000,
            },
            settings.INTERNAL_JWT_SECRET,
            algorithm="HS256",
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client

    def board_status(self, board_id):
        response = self.client.get(f"/api/sessions/{self.task_id}/team-board")
        assert response.status_code == 200, response.content
        return next(
            task["status"] for task in response.json()["tasks"] if task["id"] == board_id
        )

    def create_board_task(self, teammate, key="board"):
        response = self.internal_client().post(
            f"/internal/research-tasks/{self.task_id}/team-tasks",
            {
                "title": "调查文献",
                "detail": "完成文献调查",
                "assignee_actor_id": teammate["actor_id"],
                "dependency_ids": [],
                "idempotency_key": key,
            },
            format="json",
        )
        assert response.status_code == 202, response.content
        return response.json()["task"]["id"]

    def start(self, teammate):
        return next(
            request
            for request in self.runtime.started_teammates
            if str(request.teammate_id) == teammate["id"]
        )

    def event(self, kind, **data):
        EventConsumer().handle_event(
            SSEEvent(
                id=str(Uuid7.new()),
                type=kind,
                session_id=self.task_id,
                data={
                    "tenant_id": str(self.owner.tenant_id),
                    "actor_kind": "teammate",
                    **data,
                },
                created_at=datetime.now(UTC),
            )
        )

    def report(self, teammate, run_id, status, summary=None, team_task_id=None):
        data = {
            "run_id": run_id,
            "status": status,
            "actor_id": teammate["actor_id"],
            "teammate_id": teammate["id"],
            "summary": summary,
        }
        if team_task_id is not None:
            data["team_task_id"] = team_task_id
        if status == "error":
            data["error"] = {"code": "TIMEOUT", "message": "timeout"}
        self.event(SSEEventType.RUN_COMPLETED, **data)

    def teammate_status_event(self, teammate, run_id, status):
        self.event(
            SSEEventType.SESSION_STATUS,
            run_id=run_id,
            status=status,
            actor_id=teammate["actor_id"],
            teammate_id=teammate["id"],
        )

    def teammate_waits(self, teammate):
        request = self.start(teammate)
        self.teammate_status_event(teammate, request.run_id, "waiting")
        return request.run_id

    def request_confirmation(self, teammate, run_id):
        interrupt_id = f"gate-{uuid4()}"
        self.event(
            SSEEventType.INTERRUPT_REQUESTED,
            run_id=run_id,
            interrupt_id=interrupt_id,
            actor_id=teammate["actor_id"],
            teammate_id=teammate["id"],
            user_id=str(self.owner.id),
            reviews=[
                {
                    "tool_call_id": "call-danger",
                    "tool_name": "search_compounds",
                    "mcp_server": "knowledge",
                    "input": {},
                    "reason": "需要人工确认",
                }
            ],
        )
        return interrupt_id

    def confirm(self, interrupt_id, key="confirm-decision"):
        response = self.client.post(
            f"/api/sessions/{self.task_id}/interrupts/{interrupt_id}/resume",
            {"action": "confirm"},
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=key,
        )
        assert response.status_code == 202, response.content
        return response.json()["run_id"]

    def confirmations(self):
        response = self.client.get(f"/api/sessions/{self.task_id}/confirmations")
        assert response.status_code == 200, response.content
        return response.json()["confirmations"]

    def test_cancelling_goal_retires_created_waiting_and_executing_teammates(self):
        goal = self.create_goal()
        executing = self.create_teammate("executing")
        waiting = self.create_teammate("waiting")
        assert self.dispatch_teammates() == 2
        self.teammate_waits(waiting)
        queued = self.create_teammate("queued")
        assert self.statuses() == {
            executing["id"]: "executing",
            waiting["id"]: "waiting",
            queued["id"]: "created",
        }

        assert self.cancel_goal(goal["id"])["status"] == "cancelled"

        assert self.statuses() == {
            executing["id"]: "cancelled",
            waiting["id"]: "cancelled",
            queued["id"]: "cancelled",
        }
        assert self.dispatch_teammates() == 0
        assert sorted(
            str(request.teammate_id) for request in self.runtime.cancelled_teammates
        ) == sorted([executing["id"], waiting["id"]])
        assert {str(request.teammate_id) for request in self.runtime.started_teammates} == {
            executing["id"],
            waiting["id"],
        }
        assert self.dispatch_teammates() == 0
        assert len(self.runtime.cancelled_teammates) == 2

    @pytest.mark.parametrize("path", ["pause", "stop"])
    def test_pausing_or_stopping_before_cancel_still_retires_every_teammate(self, path):
        goal = self.create_goal()
        executing = self.create_teammate("executing")
        assert self.dispatch_teammates() == 1
        queued = self.create_teammate("queued")

        if path == "pause":
            response = self.client.post(f"{self.goals_url}/{goal['id']}/pause")
            assert response.status_code == 200, response.content
        else:
            response = self.client.post(f"/api/sessions/{self.task_id}/stop")
            assert response.status_code == 202, response.content
        assert self.client.get(self.goals_url).json()["goals"][0]["status"] == "paused"
        assert self.dispatch_teammates() == 0
        assert [str(request.teammate_id) for request in self.runtime.cancelled_teammates] == [
            executing["id"]
        ]
        assert self.statuses() == {executing["id"]: "executing", queued["id"]: "created"}

        assert self.cancel_goal(goal["id"])["status"] == "cancelled"
        assert self.statuses() == {executing["id"]: "cancelled", queued["id"]: "cancelled"}
        assert self.dispatch_teammates() == 0
        assert [str(request.teammate_id) for request in self.runtime.cancelled_teammates] == [
            executing["id"]
        ]
        assert {str(request.teammate_id) for request in self.runtime.started_teammates} == {
            executing["id"]
        }

    def test_cancelling_goal_releases_active_teammate_slots(self):
        goal = self.create_goal()
        created = [self.create_teammate(f"active-{index}") for index in range(8)]
        rejected = self.collaboration.call_create(
            self.task_id, self.owner.tenant_id, self.owner.id, key="overflow"
        )
        assert rejected.status_code == 409, rejected.content

        assert self.cancel_goal(goal["id"])["status"] == "cancelled"

        statuses = self.statuses()
        assert all(statuses[item["id"]] == "cancelled" for item in created)
        accepted = self.collaboration.call_create(
            self.task_id, self.owner.tenant_id, self.owner.id, key="after-cancel"
        )
        assert accepted.status_code == 202, accepted.content
        assert self.statuses()[accepted.json()["teammate"]["id"]] == "created"

    def test_cancel_keeps_existing_terminal_states_and_ignores_other_teammates(self):
        standalone = self.create_teammate("standalone")
        assert self.dispatch_teammates() == 1
        goal = self.create_goal()
        failed = self.create_teammate("failed")
        done = self.create_teammate("done")
        retired = self.create_teammate("retired")
        active = self.create_teammate("active")
        assert self.dispatch_teammates() == 4
        self.report(failed, self.start(failed).run_id, "error")
        self.report(done, self.start(done).run_id, "completed", "结论")
        cancelled = self.client.post(
            f"/api/sessions/{self.task_id}/teammates/{retired['id']}/cancel"
        )
        assert cancelled.status_code == 202, cancelled.content
        kept = self.client.post(f"/api/sessions/{self.task_id}/teammates/{done['id']}/cancel")
        assert kept.status_code == 202, kept.content
        assert kept.json()["teammate"]["status"] == "completed"

        assert self.cancel_goal(goal["id"])["status"] == "cancelled"

        assert self.statuses() == {
            standalone["id"]: "executing",
            failed["id"]: "failed",
            done["id"]: "completed",
            retired["id"]: "cancelled",
            active["id"]: "cancelled",
        }
        assert self.dispatch_teammates() == 0
        assert {str(request.teammate_id) for request in self.runtime.cancelled_teammates} == {
            retired["id"],
            active["id"],
        }
        # A teammate that was already terminal before the goal ended keeps its own outcome.
        self.report(retired, self.start(retired).run_id, "error")
        assert self.statuses()[retired["id"]] == "cancelled"

    def test_cancelling_one_goal_leaves_another_goal_and_its_teammates_running(self):
        first_goal = self.create_goal(objective="第一个")
        first = self.create_teammate("first")
        other_client = Client()
        users.login(other_client, self.owner)
        other_task = other_client.post("/api/sessions", {}, content_type="application/json").json()
        other_task_id = other_task["session"]["id"]
        self.create_goal(objective="第二个", task_id=other_task_id, client=other_client)
        second = self.create_teammate("second", task_id=other_task_id)
        assert self.dispatch_teammates() == 2

        assert self.cancel_goal(first_goal["id"])["status"] == "cancelled"

        assert self.statuses() == {first["id"]: "cancelled"}
        assert self.statuses(task_id=other_task_id, client=other_client) == {
            second["id"]: "executing"
        }
        goals = other_client.get(f"/api/sessions/{other_task_id}/goals").json()["goals"]
        assert [goal["status"] for goal in goals] == ["running"]

    def test_repeated_cancel_and_late_reports_keep_cancelled_state(self):
        goal = self.create_goal()
        teammate = self.create_teammate("late")
        assert self.dispatch_teammates() == 1
        run_id = self.start(teammate).run_id

        first = self.cancel_goal(goal["id"])
        assert self.cancel_goal(goal["id"]) == first
        assert self.dispatch_teammates() == 0
        assert len(self.runtime.cancelled_teammates) == 1

        self.report(teammate, run_id, "completed", "迟到的结论")
        self.teammate_status_event(teammate, run_id, "running")
        assert self.statuses() == {teammate["id"]: "cancelled"}

        for _ in range(2):
            self.periodic()
        assert self.statuses() == {teammate["id"]: "cancelled"}
        assert self.runtime.runs == []
        assert self.runtime.resumes == []
        assert self.runtime.started_teammates == [self.start(teammate)]
        assert len(self.runtime.cancelled_teammates) == 1
        assert self.dispatch_teammates() == 0

    @pytest.mark.parametrize("action", ["cancel", "complete"])
    def test_goal_retired_teammate_turns_failed_when_runtime_reports_failure(self, action):
        goal = self.create_goal()
        main_run = self.start_main_run(goal)
        teammate = self.create_teammate("worker")
        assert self.dispatch_teammates() == 1
        run_id = self.start(teammate).run_id
        if action == "cancel":
            self.cancel_goal(goal["id"])
        else:
            assert self.complete_goal(goal, main_run)["ok"] is True
        assert self.statuses() == {teammate["id"]: "cancelled"}

        self.report(teammate, run_id, "error")
        assert self.statuses() == {teammate["id"]: "failed"}

        self.report(teammate, run_id, "completed", "迟到的结论")
        self.teammate_status_event(teammate, run_id, "running")
        assert self.statuses() == {teammate["id"]: "failed"}
        self.dispatch_teammates()
        self.periodic()
        assert self.statuses() == {teammate["id"]: "failed"}

    def test_dispatch_retires_team_when_it_meets_a_cancelled_goal(self):
        goal = self.create_goal()
        executing = self.create_teammate("executing")
        assert self.dispatch_teammates() == 1
        queued = self.create_teammate("queued")
        # Precondition: a goal already terminal while its teammates were left active.
        Goal.objects.using("session").filter(pk=goal["id"]).update(status="cancelled")

        assert self.dispatch_teammates() == 0
        assert [str(request.teammate_id) for request in self.runtime.started_teammates] == [
            executing["id"]
        ]
        assert self.statuses() == {
            executing["id"]: "cancelled",
            queued["id"]: "cancelled",
        }
        assert self.dispatch_teammates() == 0
        assert [str(request.teammate_id) for request in self.runtime.cancelled_teammates] == [
            executing["id"]
        ]
        assert self.dispatch_teammates() == 0
        assert len(self.runtime.cancelled_teammates) == 1

    def test_late_report_after_goal_cancel_closes_board_without_waking_goal(self):
        goal = self.create_goal()
        teammate = self.create_teammate("worker")
        board_id = self.create_board_task(teammate, key="late-board")
        assert self.dispatch_teammates() == 1
        run_id = self.start(teammate).run_id
        assert self.board_status(board_id) == "executing"

        self.cancel_goal(goal["id"])

        self.report(teammate, run_id, "completed", "迟到的结论", team_task_id=board_id)
        assert self.statuses() == {teammate["id"]: "cancelled"}
        assert self.board_status(board_id) == "completed"
        goals = self.client.get(self.goals_url).json()["goals"]
        assert [item["status"] for item in goals] == ["cancelled"]
        for _ in range(2):
            self.periodic()
        assert self.runtime.runs == []

    def test_user_cancelled_teammate_late_runtime_event_closes_board(self):
        teammate = self.create_teammate("worker")
        board_id = self.create_board_task(teammate, key="user-cancel-board")
        assert self.dispatch_teammates() == 1
        run_id = self.start(teammate).run_id
        assert self.board_status(board_id) == "executing"

        cancelled = self.client.post(
            f"/api/sessions/{self.task_id}/teammates/{teammate['id']}/cancel"
        )
        assert cancelled.status_code == 202, cancelled.content
        assert self.statuses() == {teammate["id"]: "cancelled"}

        self.report(teammate, run_id, "completed", "迟到的结论", team_task_id=board_id)
        assert self.statuses() == {teammate["id"]: "cancelled"}
        assert self.board_status(board_id) == "completed"

    def test_completing_goal_retires_created_waiting_and_executing_teammates(self):
        goal = self.create_goal()
        main_run = self.start_main_run(goal)
        executing = self.create_teammate("executing")
        waiting = self.create_teammate("waiting")
        assert self.dispatch_teammates() == 2
        waiting_run = self.teammate_waits(waiting)
        queued = self.create_teammate("queued")
        assert self.statuses() == {
            executing["id"]: "executing",
            waiting["id"]: "waiting",
            queued["id"]: "created",
        }

        assert self.complete_goal(goal, main_run, summary="已完成的结论")["ok"] is True
        assert self.goal_state(goal["id"])["status"] == "completed"

        assert self.statuses() == {
            executing["id"]: "cancelled",
            waiting["id"]: "cancelled",
            queued["id"]: "cancelled",
        }
        assert self.dispatch_teammates() == 0
        assert sorted(
            str(request.teammate_id) for request in self.runtime.cancelled_teammates
        ) == sorted([executing["id"], waiting["id"]])
        assert {str(request.teammate_id) for request in self.runtime.started_teammates} == {
            executing["id"],
            waiting["id"],
        }
        assert self.dispatch_teammates() == 0
        assert len(self.runtime.cancelled_teammates) == 2

        self.report(executing, self.start(executing).run_id, "completed", "迟到的结论")
        self.report(waiting, waiting_run, "completed", "迟到的结论")
        assert self.statuses() == {
            executing["id"]: "cancelled",
            waiting["id"]: "cancelled",
            queued["id"]: "cancelled",
        }

    def test_completing_goal_releases_active_teammate_slots(self):
        goal = self.create_goal()
        main_run = self.start_main_run(goal)
        created = [self.create_teammate(f"active-{index}") for index in range(8)]
        rejected = self.collaboration.call_create(
            self.task_id, self.owner.tenant_id, self.owner.id, key="overflow"
        )
        assert rejected.status_code == 409, rejected.content

        assert self.complete_goal(goal, main_run)["ok"] is True

        statuses = self.statuses()
        assert all(statuses[item["id"]] == "cancelled" for item in created)
        accepted = self.collaboration.call_create(
            self.task_id, self.owner.tenant_id, self.owner.id, key="after-complete"
        )
        assert accepted.status_code == 202, accepted.content
        assert self.statuses()[accepted.json()["teammate"]["id"]] == "created"

    def test_completed_goal_keeps_result_and_ignores_late_reports_and_repeated_scans(self):
        goal = self.create_goal()
        main_run = self.start_main_run(goal)
        teammate = self.create_teammate("worker")
        assert self.dispatch_teammates() == 1
        run_id = self.start(teammate).run_id

        assert self.complete_goal(goal, main_run, summary="最终结论")["ok"] is True
        completed = self.goal_state(goal["id"])
        assert completed["status"] == "completed"
        assert completed["report"]["summary"] == "最终结论"
        revision = completed["revision"]

        assert self.complete_goal(goal, main_run, revision=revision)["ok"] is False
        assert self.goal_state(goal["id"]) == completed
        assert self.dispatch_teammates() == 0
        assert [str(request.teammate_id) for request in self.runtime.cancelled_teammates] == [
            teammate["id"]
        ]

        self.report(teammate, run_id, "completed", "迟到的结论")
        assert self.statuses() == {teammate["id"]: "cancelled"}
        assert self.goal_state(goal["id"]) == completed

        for _ in range(2):
            self.periodic()
        assert self.statuses() == {teammate["id"]: "cancelled"}
        assert self.goal_state(goal["id"]) == completed
        assert len(self.runtime.runs) == 1
        assert len(self.runtime.resumes) == 0
        assert len(self.runtime.started_teammates) == 1
        assert len(self.runtime.cancelled_teammates) == 1
        assert self.dispatch_teammates() == 0

    def test_completing_goal_keeps_terminal_states_and_ignores_other_teammates(self):
        standalone = self.create_teammate("standalone")
        assert self.dispatch_teammates() == 1
        goal = self.create_goal()
        main_run = self.start_main_run(goal)
        failed = self.create_teammate("failed")
        done = self.create_teammate("done")
        retired = self.create_teammate("retired")
        active = self.create_teammate("active")
        assert self.dispatch_teammates() == 4
        self.report(failed, self.start(failed).run_id, "error")
        self.report(done, self.start(done).run_id, "completed", "结论")
        cancelled = self.client.post(
            f"/api/sessions/{self.task_id}/teammates/{retired['id']}/cancel"
        )
        assert cancelled.status_code == 202, cancelled.content
        kept = self.client.post(f"/api/sessions/{self.task_id}/teammates/{done['id']}/cancel")
        assert kept.status_code == 202, kept.content
        assert kept.json()["teammate"]["status"] == "completed"

        assert self.complete_goal(goal, main_run)["ok"] is True

        assert self.statuses() == {
            standalone["id"]: "executing",
            failed["id"]: "failed",
            done["id"]: "completed",
            retired["id"]: "cancelled",
            active["id"]: "cancelled",
        }
        assert self.dispatch_teammates() == 0
        assert {str(request.teammate_id) for request in self.runtime.cancelled_teammates} == {
            retired["id"],
            active["id"],
        }

    def test_completing_one_goal_leaves_another_goal_and_its_teammates_running(self):
        first_goal = self.create_goal(objective="第一个")
        main_run = self.start_main_run(first_goal)
        first = self.create_teammate("first")
        other_client = Client()
        users.login(other_client, self.owner)
        other_task = other_client.post("/api/sessions", {}, content_type="application/json").json()
        other_task_id = other_task["session"]["id"]
        self.create_goal(objective="第二个", task_id=other_task_id, client=other_client)
        second = self.create_teammate("second", task_id=other_task_id)
        assert self.dispatch_teammates() == 2

        assert self.complete_goal(first_goal, main_run)["ok"] is True

        assert self.statuses() == {first["id"]: "cancelled"}
        assert self.statuses(task_id=other_task_id, client=other_client) == {
            second["id"]: "executing"
        }
        goals = other_client.get(f"/api/sessions/{other_task_id}/goals").json()["goals"]
        assert [goal["status"] for goal in goals] == ["running"]

    def test_dispatch_retires_team_when_it_meets_a_completed_goal(self):
        goal = self.create_goal()
        executing = self.create_teammate("executing")
        assert self.dispatch_teammates() == 1
        queued = self.create_teammate("queued")
        # Precondition: a goal already terminal while its teammates were left active.
        Goal.objects.using("session").filter(pk=goal["id"]).update(status="completed")

        assert self.dispatch_teammates() == 0
        assert [str(request.teammate_id) for request in self.runtime.started_teammates] == [
            executing["id"]
        ]
        assert self.statuses() == {
            executing["id"]: "cancelled",
            queued["id"]: "cancelled",
        }
        assert self.dispatch_teammates() == 0
        assert [str(request.teammate_id) for request in self.runtime.cancelled_teammates] == [
            executing["id"]
        ]
        assert self.dispatch_teammates() == 0
        assert len(self.runtime.cancelled_teammates) == 1

    def test_completing_goal_retires_teammate_waiting_for_confirmation(self):
        goal = self.create_goal()
        main_run = self.start_main_run(goal)
        waiting = self.create_teammate("waiting-gate")
        assert self.dispatch_teammates() == 1
        interrupt_id = self.request_confirmation(waiting, self.start(waiting).run_id)
        assert self.statuses() == {waiting["id"]: "waiting"}
        assert [item["interrupt_id"] for item in self.confirmations()] == [interrupt_id]

        assert self.complete_goal(goal, main_run)["ok"] is True

        assert self.statuses() == {waiting["id"]: "cancelled"}
        assert self.confirmations() == []
        assert self.dispatch_teammates() == 0
        assert [str(request.teammate_id) for request in self.runtime.cancelled_teammates] == [
            waiting["id"]
        ]

    def test_completing_goal_cancels_the_run_reserved_by_a_teammate_confirmation(self):
        goal = self.create_goal()
        main_run = self.start_main_run(goal)
        teammate = self.create_teammate("resuming")
        assert self.dispatch_teammates() == 1
        interrupt_id = self.request_confirmation(teammate, self.start(teammate).run_id)
        resumed_run_id = self.confirm(interrupt_id)
        assert self.statuses() == {teammate["id"]: "executing"}
        assert self.runtime.resumes[-1].run_id == resumed_run_id

        assert self.complete_goal(goal, main_run)["ok"] is True
        assert self.statuses() == {teammate["id"]: "cancelled"}
        assert self.dispatch_teammates() == 0
        assert [str(request.teammate_id) for request in self.runtime.cancelled_teammates] == [
            teammate["id"]
        ]
        assert self.runtime.cancelled_teammates[0].run_id == resumed_run_id

        for _ in range(2):
            self.periodic()
        assert len(self.runtime.resumes) == 1
        assert len(self.runtime.runs) == 1
        assert len(self.runtime.started_teammates) == 1
        assert self.statuses() == {teammate["id"]: "cancelled"}

    def test_completing_goal_voids_a_pending_teammate_resume_request(self):
        goal = self.create_goal()
        main_run = self.start_main_run(goal)
        teammate = self.create_teammate("pending-resume")
        assert self.dispatch_teammates() == 1
        interrupt_id = self.request_confirmation(teammate, self.start(teammate).run_id)
        # Precondition: the decision was stored while its Outbox stayed undelivered.
        decided = DjangoConfirmationRepository().decide(
            interrupt_id,
            ConfirmationRequest(
                session_id=UUID(self.task_id),
                tenant_id=self.owner.tenant_id,
                user_id=self.owner.id,
                expected_version=1,
                decision=ConfirmationDecision(
                    action="confirm",
                    response={"action": "confirm"},
                    idempotency_key="pending-resume-decided",
                ),
            ),
            datetime.now(UTC),
        )
        assert decided.resume_run_id

        assert self.complete_goal(goal, main_run)["ok"] is True
        assert self.statuses() == {teammate["id"]: "cancelled"}
        for _ in range(2):
            self.periodic()
        assert self.runtime.resumes == []
        assert len(self.runtime.runs) == 1
        assert self.dispatch_teammates() == 0
        assert [str(request.teammate_id) for request in self.runtime.cancelled_teammates] == [
            teammate["id"]
        ]
        assert self.runtime.cancelled_teammates[0].run_id == decided.resume_run_id

    def test_pausing_then_user_cancelling_requests_one_runtime_cancel(self):
        goal = self.create_goal()
        teammate = self.create_teammate("worker")
        assert self.dispatch_teammates() == 1
        assert self.client.post(f"{self.goals_url}/{goal['id']}/pause").status_code == 200
        cancelled = self.client.post(
            f"/api/sessions/{self.task_id}/teammates/{teammate['id']}/cancel"
        )
        assert cancelled.status_code == 202, cancelled.content

        assert self.dispatch_teammates() == 0
        assert len(self.runtime.cancelled_teammates) == 1
        assert self.cancel_goal(goal["id"])["status"] == "cancelled"
        assert self.dispatch_teammates() == 0
        assert len(self.runtime.cancelled_teammates) == 1

    def test_confirmation_overwriting_a_waiting_run_requests_a_single_cancel(self):
        goal = self.create_goal()
        teammate = self.create_teammate("worker")
        assert self.dispatch_teammates() == 1
        first_run = self.start(teammate).run_id
        assert self.client.post(f"{self.goals_url}/{goal['id']}/pause").status_code == 200
        self.teammate_status_event(teammate, first_run, "waiting")
        interrupt_id = self.request_confirmation(teammate, first_run)
        resumed_run_id = self.confirm(interrupt_id)
        assert resumed_run_id != first_run

        assert self.cancel_goal(goal["id"])["status"] == "cancelled"
        assert self.dispatch_teammates() == 0
        assert [request.run_id for request in self.runtime.cancelled_teammates] == [
            resumed_run_id
        ]
        assert self.dispatch_teammates() == 0
        assert len(self.runtime.cancelled_teammates) == 1

    def complete_goal(self, goal, run_id, *, revision=None, summary="完成目标"):
        if revision is None:
            revision = next(
                item["revision"]
                for item in self.client.get(self.goals_url).json()["goals"]
                if item["id"] == goal["id"]
            )
        token = InternalToken.issue(
            secret=settings.INTERNAL_JWT_SECRET,
            tenant_id=str(self.owner.tenant_id),
            user_id=str(self.owner.id),
            session_id=self.task_id,
            request_id=run_id,
            actor_id="main",
            actor_kind="main_assistant",
            scope="runtime:goal",
        )
        response = APIClient().post(
            f"/internal/research-tasks/{self.task_id}/goal",
            {
                "id": goal["id"],
                "revision": revision,
                "tool": "complete_goal",
                "args": {
                    "summary": summary,
                    "requirements": [
                        {
                            "requirement": "目标已满足",
                            "satisfied": True,
                            "evidence": "已核验的定性依据",
                            "limitations": "无",
                        }
                    ],
                },
            },
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == 200, response.content
        return response.json()

    def goal_state(self, goal_id):
        return next(
            goal
            for goal in self.client.get(self.goals_url).json()["goals"]
            if goal["id"] == goal_id
        )
