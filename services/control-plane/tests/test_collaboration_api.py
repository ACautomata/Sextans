from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import jwt
import pytest
from adapter.db.collaboration_dispatch import DjangoTeammateDispatcher
from adapter.db.collaboration_repository import DjangoTeammateRepository
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import (
    ReviewConfirmation,
    Session,
    TaskEvent,
    TaskEventOutbox,
    Teammate,
)
from adapter.events.redis_stream import RedisEventStreamReader
from adapter.events.task_events import TaskEventOutboxRelay, TaskEventProjection
from application.collaboration.dispatch import DispatchTeammateRuns
from application.collaboration.model import CollaborationScope
from application.events.model import EventInput
from application.session.use_case import RecordSessionStatus
from django.conf import settings
from rest_framework.test import APIClient
from sextans.common import InternalToken, Uuid7
from sextans.contracts import SSEEvent, SSEEventType
from testsupport.rbac_fixtures import tenants, users


class RecordingTeammateRuntime:
    def __init__(self) -> None:
        self.started = []
        self.cancelled = []

    def start_teammate(self, request):
        self.started.append(request)
        return request.run_id

    def cancel_teammate(self, request):
        self.cancelled.append(request)
        return True


class DispatchRecordingRuntime:
    def __init__(self) -> None:
        self.started = []

    def start_teammate(self, request):
        self.started.append(request)

    def cancel_teammate(self, request):
        return True


class RejectingMailboxRuntime:
    def start_teammate(self, request):
        raise AssertionError("a mailbox turn must not replace a pending gate run")


class ExpiringTeammateRuntime:
    def __init__(self) -> None:
        self.started = 0
        self.cancelled = []

    def start_teammate(self, request):
        self.started += 1
        return request.run_id

    def cancel_teammate(self, request):
        self.cancelled.append(request)
        return True


class TestCollaborationApi:
    def make_task(self, *, role: str = "member"):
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
        return task_id, tenant_id, user_id, role

    def call_create(
        self,
        task_id,
        tenant_id,
        user_id,
        *,
        actor_kind="main_assistant",
        role="member",
        key="create-1",
    ):
        token = jwt.encode(
            {
                "tenant_id": str(tenant_id),
                "user_id": str(user_id),
                "request_id": key,
                "scope": "mcp:collaboration",
                "actor_kind": actor_kind,
                "actor_id": "main",
                "role": role,
                "allowed_tools": ["search_compounds"],
                "session_id": str(task_id),
                "exp": 4_000_000_000,
            },
            settings.INTERNAL_JWT_SECRET,
            algorithm="HS256",
        )
        return APIClient().post(
            f"/internal/research-tasks/{task_id}/teammates",
            {
                "name": "文献调查员",
                "task": "调查磺酸内酯的公开文献依据",
                "tools": ["search_compounds"],
                "context_refs": [],
                "idempotency_key": key,
                "budget": {"max_tool_calls": 3, "timeout_seconds": 30},
            },
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_public_creation_is_accepted_once_without_waiting_for_completion(self) -> None:
        task_id, tenant_id, user_id, role = self.make_task()
        first = self.call_create(task_id, tenant_id, user_id, role=role)
        second = self.call_create(task_id, tenant_id, user_id, role=role)

        assert first.status_code == 202, first.content
        assert second.status_code == 202, second.content
        assert first.json()["teammate"]["id"] == second.json()["teammate"]["id"]
        assert first.json()["teammate"]["status"] == "created"
        assert first.json()["teammate"]["actor_id"].startswith("teammate:")
        assert first.json()["pending"] is True
        assert first.json()["operation_id"] == first.json()["teammate"]["id"]

    @pytest.mark.django_db(databases=["default", "session"])
    def test_terminal_teammate_event_updates_projection_and_wakes_the_waiting_main(self) -> None:

        task_id, tenant_id, user_id, role = self.make_task()
        response = self.call_create(task_id, tenant_id, user_id, role=role)
        teammate_id = response.json()["teammate"]["id"]
        actor_id = response.json()["teammate"]["actor_id"]
        Session.objects.using("session").filter(id=task_id).update(
            run_state="waiting", active_run_id=None, waiting_for=[{"operation_id": teammate_id}]
        )
        event = SSEEvent(
            id=str(Uuid7.new()),
            type=SSEEventType.RUN_COMPLETED,
            session_id=str(task_id),
            data={
                "run_id": "teammate-run",
                "status": "completed",
                "actor_kind": "teammate",
                "actor_id": actor_id,
                "teammate_id": teammate_id,
                "summary": "协作者独立结论",
                "raw_record_refs": [str(uuid4())],
            },
            created_at=datetime.now(UTC),
        )
        TaskEventProjection().handle(event)
        TaskEventProjection().handle(event)

        row = Teammate.objects.using("session").get(id=teammate_id)
        assert row.status == "completed"
        assert row.result == "协作者独立结论"
        terminal = TaskEvent.objects.using("session").get(event_type="teammate.completed")
        assert terminal.actor_kind == "teammate"
        assert terminal.actor_id == actor_id
        assert terminal.payload["operation_id"] == teammate_id
        decision = DjangoEventRepository().dispatch(task_id, "main-wakeup")
        assert decision.request is not None
        assert decision.request.wakeups[0].operation_id == teammate_id
        assert decision.request.wakeups[0].output["teammate"]["result"] == "协作者独立结论"
        assert Teammate.objects.using("session").count() == 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_viewer_other_owner_tool_escalation_and_capacity_are_denied(self) -> None:
        task_id, tenant_id, user_id, _ = self.make_task()
        viewer = self.call_create(task_id, tenant_id, user_id, role="viewer")
        assert viewer.status_code == 403

        other_task_id, _, other_user_id, _ = self.make_task()
        Session.objects.using("session").filter(id=other_task_id).update(
            tenant_id=tenant_id, user_id=other_user_id
        )
        other_owner = self.call_create(
            other_task_id, tenant_id, user_id, role="member", key="member-other"
        )
        assert other_owner.status_code == 403

        assert self.call_create(task_id, tenant_id, user_id, key="active-1").status_code == 202

        escalation = APIClient().post(
            f"/internal/research-tasks/{task_id}/teammates",
            {
                "name": "越权工具",
                "task": "试图扩大工具范围",
                "tools": ["delete_compounds"],
                "context_refs": [],
                "idempotency_key": "tool-escalation",
                "budget": {},
            },
            format="json",
            HTTP_AUTHORIZATION=self.call_create(
                task_id, tenant_id, user_id, key="scope-token"
            ).request["HTTP_AUTHORIZATION"],
        )
        assert escalation.status_code in {400, 409}

        assert self.call_create(task_id, tenant_id, user_id, key="active-2").status_code == 202
        for index in range(3, 8):
            assert (
                self.call_create(task_id, tenant_id, user_id, key=f"active-{index}").status_code
                == 202
            )
        assert self.call_create(task_id, tenant_id, user_id, key="active-overflow").status_code in {
            400,
            409,
        }

    @pytest.mark.django_db(databases=["default", "session"])
    def test_user_can_list_and_cancel_owned_teammate_but_viewer_cannot_cancel(self) -> None:

        member = users.create(tenant=tenants.create(), role="member")
        task_id = uuid4()
        Session.objects.using("session").create(
            id=task_id,
            tenant_id=member.tenant_id,
            user_id=member.id,
            kind="research_task",
            status="active",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        created = self.call_create(task_id, member.tenant_id, member.id, key="browser-cancel")
        teammate_id = created.json()["teammate"]["id"]
        client = APIClient()
        users.login(client, member)

        listed = client.get(f"/api/sessions/{task_id}/teammates")
        assert listed.status_code == 200, listed.content
        assert listed.json()["teammates"][0]["id"] == teammate_id
        cancelled = client.post(f"/api/sessions/{task_id}/teammates/{teammate_id}/cancel")
        assert cancelled.status_code == 202, cancelled.content
        assert cancelled.json()["teammate"]["status"] == "cancelled"
        again = client.post(f"/api/sessions/{task_id}/teammates/{teammate_id}/cancel")
        assert again.status_code == 202
        assert again.json()["teammate"]["status"] == "cancelled"

        viewer = users.create(tenant=member.tenant, role="viewer")
        users.login(client, viewer)
        denied = client.post(f"/api/sessions/{task_id}/teammates/{teammate_id}/cancel")
        assert denied.status_code == 403

    @pytest.mark.django_db(databases=["default", "session"])
    def test_cancelled_work_never_dispatches_and_running_cancel_is_relayed(self) -> None:

        task_id, tenant_id, user_id, _ = self.make_task()
        created = self.call_create(task_id, tenant_id, user_id, key="cancel-before-dispatch")
        teammate_id = UUID(created.json()["teammate"]["id"])
        scope = CollaborationScope(tenant_id, user_id, task_id, "member")

        runtime = RecordingTeammateRuntime()
        repository = DjangoTeammateRepository()
        repository.cancel(scope, teammate_id, datetime.now(UTC))
        assert DispatchTeammateRuns(DjangoTeammateDispatcher(), runtime).execute() == 0
        assert runtime.started == []

        second = self.call_create(task_id, tenant_id, user_id, key="cancel-after-dispatch")
        dispatcher = DjangoTeammateDispatcher()
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 1
        second_id = UUID(second.json()["teammate"]["id"])
        repository.cancel(scope, second_id, datetime.now(UTC))
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 0
        assert len(runtime.cancelled) == 1
        assert runtime.cancelled[0].teammate_id == second_id

    @pytest.mark.django_db(databases=["default", "session"])
    def test_failed_operation_acknowledges_unpublished_dispatch_without_second_effect(self) -> None:

        task_id, tenant_id, user_id, _ = self.make_task()
        created = self.call_create(task_id, tenant_id, user_id, key="failure-before-dispatch")
        teammate_id = created.json()["teammate"]["id"]

        runtime = DispatchRecordingRuntime()
        dispatcher = DjangoTeammateDispatcher()
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 1
        outbox = TaskEventOutbox.objects.using("session").get(
            event_type="teammate.run.requested", payload__teammate_id=teammate_id
        )
        outbox.published_at = None
        outbox.save(using="session", update_fields=["published_at"])
        Teammate.objects.using("session").filter(id=teammate_id).update(
            deadline_at=datetime(2000, 1, 1, tzinfo=UTC)
        )
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 0
        assert dispatcher.pending() == []
        assert len(runtime.started) == 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_mailbox_message_waits_for_pending_confirmation_without_rebinding_its_run(self) -> None:

        task_id, tenant_id, user_id, _ = self.make_task()
        created = self.call_create(task_id, tenant_id, user_id, key="gate-mailbox")
        actor_id = created.json()["teammate"]["actor_id"]
        teammate = Teammate.objects.using("session").get(actor_id=actor_id)
        teammate.status = "waiting"
        teammate.run_id = "gate-run"
        teammate.save(using="session", update_fields=["status", "run_id"])
        ReviewConfirmation.objects.using("session").create(
            id=Uuid7.new(),
            tenant_id=tenant_id,
            session_id=task_id,
            interrupt_id="pending-mailbox-gate",
            actor_kind="teammate",
            actor_id=actor_id,
            run_id="gate-run",
            user_id=user_id,
            reviews=[{"tool_call_id": "dangerous-call"}],
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        outbox = TaskEventOutbox.objects.using("session").create(
            id=Uuid7.new(),
            tenant_id=tenant_id,
            task_id=task_id,
            event_type="teammate.run.requested",
            idempotency_key="mailbox-while-gated",
            payload={
                "teammate_id": str(teammate.id),
                "run_id": "unrelated-mailbox-run",
                "request_id": "mailbox-while-gated",
                "message_id": str(uuid4()),
            },
            created_at=datetime.now(UTC),
        )

        assert (
            DispatchTeammateRuns(DjangoTeammateDispatcher(), RejectingMailboxRuntime()).execute()
            == 0
        )
        teammate.refresh_from_db(using="session")
        outbox.refresh_from_db(using="session")
        assert teammate.run_id == "gate-run"
        assert teammate.status == "waiting"
        assert outbox.published_at is None

    @pytest.mark.django_db(databases=["default", "session"])
    def test_expired_teammate_is_failed_once_without_starting_another_run(self) -> None:

        task_id, tenant_id, user_id, _ = self.make_task()
        created = self.call_create(task_id, tenant_id, user_id, key="expired-run")
        teammate_id = created.json()["teammate"]["id"]

        runtime = ExpiringTeammateRuntime()
        dispatcher = DjangoTeammateDispatcher()
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 1
        Teammate.objects.using("session").filter(id=teammate_id).update(
            deadline_at=datetime(2000, 1, 1, tzinfo=UTC)
        )
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 0
        assert runtime.started == 1
        assert [request.teammate_id for request in runtime.cancelled] == [UUID(teammate_id)]
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 0
        assert len(runtime.cancelled) == 1
        row = Teammate.objects.using("session").get(id=teammate_id)
        assert row.status == "failed"
        assert row.error["code"] == "TIMEOUT"
        assert TaskEvent.objects.using("session").filter(event_type="teammate.failed").count() == 1

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_call_ids_are_scoped_to_the_goal_and_teammate_usage_is_shared(self):
        owner = users.create(tenant=tenants.create())
        client = APIClient()
        users.login(client, owner)
        call_id = str(uuid4())
        for _ in range(2):
            task_id = client.post("/api/sessions", {}, format="json").json()["session"]["id"]
            url = f"/api/sessions/{task_id}/goals"
            goal = client.post(
                url, {"objective": "比较", "request_id": str(uuid4()), "budget": 50}, format="json"
            ).json()["goal"]
            DjangoEventRepository().dispatch(task_id, str(uuid4()))
            self.call_create(task_id, owner.tenant_id, owner.id)
            runtime = RecordingTeammateRuntime()
            assert DispatchTeammateRuns(DjangoTeammateDispatcher(), runtime).execute() == 1
            request = runtime.started[0]
            token = InternalToken.issue(
                secret=settings.INTERNAL_JWT_SECRET,
                tenant_id=str(owner.tenant_id),
                user_id=str(owner.id),
                session_id=task_id,
                request_id=request.run_id,
                actor_id=request.actor_id,
                actor_kind="teammate",
                scope="runtime:goal-budget",
            )
            for payload in [{}, {"tokens": 52}, {"tokens": 52}]:
                result = APIClient().post(
                    f"/internal/research-tasks/{task_id}/goal-budget",
                    {"id": goal["id"], "call_id": call_id, **payload},
                    format="json",
                    HTTP_AUTHORIZATION=f"Bearer {token}",
                )
                assert result.status_code == 200
            saved = client.get(url).json()["goals"][0]
            assert saved["used"] == 52 and saved["status"] == "paused"
            TaskEventOutboxRelay().poll_once()

            async def replay(session_id):
                stream = RedisEventStreamReader().read_after(session_id, "0-0", block_ms=100)
                try:
                    async for frame in stream:
                        if frame is None:
                            return None
                        event = frame[1]
                        if event.type == "goal.changed" and event.data["status"] == "paused":
                            return event
                finally:
                    await stream.aclose()

            change = asyncio.run(replay(task_id))
            assert change and change.data["used"] == 52
            assert asyncio.run(replay(task_id)).id == change.id
            assert DispatchTeammateRuns(DjangoTeammateDispatcher(), runtime).execute() == 0
            assert runtime.cancelled[-1].teammate_id == request.teammate_id

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_goal_pause_interrupts_main_and_team_and_retires_queued_work(self, monkeypatch):
        owner = users.create(tenant=tenants.create())
        client = APIClient()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, format="json").json()["session"]
        task_id = task["id"]
        url = f"/api/sessions/{task_id}/goals"
        goal = client.post(
            url, {"objective": "比较", "request_id": str(uuid4())}, format="json"
        ).json()["goal"]
        events = DjangoEventRepository()
        events.dispatch(task_id, "main-goal-run")
        assert events.deliver_pending_run("main-goal-run", lambda _: None)
        stops = []
        monkeypatch.setattr(
            "adapter.runtime.client.HttpAgentRuntimeGateway.cancel",
            lambda self, request: stops.append(request.run_id),
        )
        first = self.call_create(task_id, owner.tenant_id, owner.id)
        runtime = RecordingTeammateRuntime()
        dispatch = DispatchTeammateRuns(DjangoTeammateDispatcher(), runtime)
        assert dispatch.execute() == 1
        self.call_create(task_id, owner.tenant_id, owner.id, key="queued")
        client.post(f"{url}/{goal['id']}/pause")
        assert stops == ["main-goal-run"]
        assert dispatch.execute() == 0
        assert [str(r.teammate_id) for r in runtime.cancelled] == [first.json()["teammate"]["id"]]
        client.post(f"{url}/{goal['id']}/cancel")
        assert dispatch.execute() == 0
        events.receive(EventInput(
            research_task_id=UUID(task_id),
            actor_kind="teammate",
            actor_id=first.json()["teammate"]["actor_id"],
            type="collaboration.message.received",
            correlation_id="late",
            payload={"message_id": str(uuid4()), "content": "迟到的回报"},
        ))
        client.post(url, {"objective": "新任务", "request_id": str(uuid4())}, format="json")
        RecordSessionStatus(DjangoSessionRepository()).execute(
            owner.tenant_id, UUID(task_id), "idle", "main-goal-run"
        )
        assert events.dispatch(task_id, "next").request.message is None
        assert events.deliver_pending_run("next", lambda _: None)


_collab_api = TestCollaborationApi()
make_task = _collab_api.make_task
call_create = _collab_api.call_create
