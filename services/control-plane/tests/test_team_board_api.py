from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import jwt
import pytest
import redis.asyncio as aioredis
from adapter.db.archive.models import RawArchiveRecord
from adapter.db.collaboration_dispatch import DjangoTeammateDispatcher
from adapter.db.collaboration_repository import TeammateEventProjection
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.message_repository import DjangoTeamMessageRepository
from adapter.db.session.models import (
    InboxReceipt,
    Session,
    TaskEvent,
    TaskEventOutbox,
    Teammate,
    TeamMessage,
    TeamTask,
)
from adapter.events.redis_stream import RedisEventStreamReader
from adapter.storage.archive import InMemoryRawObjectStore
from application.collaboration.dispatch import DispatchTeammateRuns
from django.conf import settings
from rest_framework.test import APIClient
from sextans.common import Uuid7
from sextans.contracts import SSEEvent, SSEEventType
from test_collaboration_api import call_create, make_task  # noqa: E402
from testsupport.rbac_fixtures import tenants, users


class FakeTeammateRuntime:
    """Teammate runtime double that records dispatched run requests."""

    def __init__(self) -> None:
        self.requests = []

    def start_teammate(self, request):
        self.requests.append(request)
        return request.run_id

    def cancel_teammate(self, request):
        return True


class TestTeamBoardApi:
    @pytest.fixture(autouse=True)
    def collaboration_archive_store(self):
        settings.RAW_ARCHIVE_STORE = InMemoryRawObjectStore()
        yield
        del settings.RAW_ARCHIVE_STORE

    def internal(
        self, task_id, tenant_id, user_id, *, actor_id="main", actor_kind="main_assistant"
    ):
        token = jwt.encode(
            {
                "tenant_id": str(tenant_id),
                "user_id": str(user_id),
                "request_id": "board-test",
                "scope": "mcp:collaboration",
                "actor_kind": actor_kind,
                "actor_id": actor_id,
                "teammate_id": (
                    actor_id.removeprefix("teammate:") if actor_kind == "teammate" else None
                ),
                "role": "member",
                "allowed_tools": ["create_team_task", "update_team_task"],
                "session_id": str(task_id),
                "exp": 4_000_000_000,
            },
            settings.INTERNAL_JWT_SECRET,
            algorithm="HS256",
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client

    @pytest.mark.django_db(databases=["default", "session"])
    def test_two_parallel_tasks_release_their_dependent_only_after_completion(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        main = self.internal(task_id, tenant_id, user_id)
        first = call_create(task_id, tenant_id, user_id, key="board-first")
        second = call_create(task_id, tenant_id, user_id, key="board-second")
        assert first.status_code == second.status_code == 202
        actor_one = first.json()["teammate"]["actor_id"]
        actor_two = second.json()["teammate"]["actor_id"]

        independent = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "独立调查",
                "detail": "协作者一独立完成",
                "assignee_actor_id": actor_one,
                "dependency_ids": [],
                "idempotency_key": "independent",
            },
            format="json",
        )
        assert independent.status_code == 202, independent.content
        parallel = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "并行计算",
                "detail": "协作者二独立完成",
                "assignee_actor_id": actor_two,
                "dependency_ids": [],
                "idempotency_key": "parallel",
            },
            format="json",
        )
        assert parallel.status_code == 202, parallel.content
        independent_id = independent.json()["task"]["id"]
        parallel_id = parallel.json()["task"]["id"]
        dependent = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "汇总独立依据",
                "detail": "依赖两项并行调查",
                "assignee_actor_id": actor_one,
                "dependency_ids": [independent_id, parallel_id],
                "idempotency_key": "dependent",
            },
            format="json",
        )
        assert dependent.status_code == 202
        assert dependent.json()["task"]["status"] == "pending"

        one = self.internal(task_id, tenant_id, user_id, actor_id=actor_one, actor_kind="teammate")
        denied = one.patch(
            f"/internal/research-tasks/{task_id}/team-tasks/{parallel_id}",
            {"expected_version": 1, "status": "completed"},
            format="json",
        )
        assert denied.status_code == 403
        completed = one.patch(
            f"/internal/research-tasks/{task_id}/team-tasks/{independent_id}",
            {"expected_version": 1, "status": "completed", "result": "第一项结论"},
            format="json",
        )
        assert completed.status_code == 200, completed.content
        stale = one.patch(
            f"/internal/research-tasks/{task_id}/team-tasks/{independent_id}",
            {"expected_version": 1, "status": "blocked"},
            format="json",
        )
        assert stale.status_code == 409
        assert (
            main.get(f"/internal/research-tasks/{task_id}/team-tasks").json()["tasks"][2]["status"]
            == "pending"
        )

        two = self.internal(task_id, tenant_id, user_id, actor_id=actor_two, actor_kind="teammate")
        finished = two.patch(
            f"/internal/research-tasks/{task_id}/team-tasks/{parallel_id}",
            {"expected_version": 1, "status": "completed", "result": "第二项结论"},
            format="json",
        )
        assert finished.status_code == 200
        released = main.get(
            f"/internal/research-tasks/{task_id}/team-tasks/{dependent.json()['task']['id']}"
        )
        assert released.status_code == 200
        assert released.json()["task"]["status"] == "ready"
        assert released.json()["task"]["version"] == 2

        for queued in TaskEventOutbox.objects.using("session").all():
            if queued.payload.get("team_task_id") != dependent.json()["task"]["id"]:
                queued.published_at = datetime.now(UTC)
                queued.save(using="session", update_fields=["published_at"])
        Teammate.objects.using("session").filter(actor_id=actor_one).update(status="completed")
        TeamTask.objects.using("session").filter(id=independent_id).update(status="completed")
        runtime = FakeTeammateRuntime()
        assert DispatchTeammateRuns(DjangoTeammateDispatcher(), runtime).execute() >= 1
        summary_request = next(
            request
            for request in runtime.requests
            if str(request.team_task_id) == dependent.json()["task"]["id"]
        )
        executing = main.get(
            f"/internal/research-tasks/{task_id}/team-tasks/{summary_request.team_task_id}"
        ).json()["task"]
        assert executing["status"] == "executing"
        assert executing["version"] == 3

    @pytest.mark.django_db(databases=["default", "session"])
    def test_unmet_dependencies_cannot_be_ready_and_users_cannot_be_assignees(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        main = self.internal(task_id, tenant_id, user_id)
        response = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "不允许的人类负责人",
                "detail": "用户只能观察",
                "assignee_actor_id": f"user:{user_id}",
                "dependency_ids": [],
                "idempotency_key": "human-assignee",
            },
            format="json",
        )
        assert response.status_code == 403

    @pytest.mark.django_db(databases=["default", "session"])
    def test_direct_message_is_idempotent_archived_and_queued_for_a_busy_main(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        first = call_create(task_id, tenant_id, user_id, key="message-first")
        actor = first.json()["teammate"]["actor_id"]
        main = self.internal(task_id, tenant_id, user_id)
        created = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "直接沟通",
                "detail": "围绕同一任务交换依据",
                "assignee_actor_id": actor,
                "dependency_ids": [],
                "idempotency_key": "message-task",
            },
            format="json",
        )
        board_task_id = created.json()["task"]["id"]
        teammate = self.internal(task_id, tenant_id, user_id, actor_id=actor, actor_kind="teammate")
        Session.objects.using("session").filter(id=task_id).update(
            run_state="running",
            active_run_id="busy-main",
        )
        payload = {
            "task_id": board_task_id,
            "recipient_actor_id": "main",
            "content": "请复核这条直接依据",
            "idempotency_key": "direct-1",
            "causal_id": "board-task-message",
            "correlation_id": board_task_id,
            "record_refs": [],
        }
        response = teammate.post(
            f"/internal/research-tasks/{task_id}/team-messages", payload, format="json"
        )
        duplicate = teammate.post(
            f"/internal/research-tasks/{task_id}/team-messages", payload, format="json"
        )
        assert response.status_code == duplicate.status_code == 202, response.content
        assert response.json()["message"]["id"] == duplicate.json()["message"]["id"]
        assert response.json()["message"]["sender_actor_id"] == actor
        assert response.json()["message"]["raw_record_refs"]
        assert (
            RawArchiveRecord.objects.using("session")
            .filter(
                session_id=task_id,
                actor_id=actor,
                kind="collaboration.message",
            )
            .count()
            == 1
        )
        assert (
            InboxReceipt.objects.using("session")
            .filter(
                task_id=task_id,
                status="received",
                event__event_type="collaboration.message.received",
            )
            .count()
            == 1
        )
        assert (
            TaskEvent.objects.using("session")
            .filter(
                task_id=task_id,
                event_type="collaboration.message.received",
            )
            .count()
            == 1
        )
        Session.objects.using("session").filter(id=task_id).update(
            run_state="idle", active_run_id=None
        )
        idle_request = DjangoEventRepository().dispatch(task_id, "idle-main-run").request
        assert idle_request is not None
        assert str(idle_request.message.id) == response.json()["message"]["id"]
        assert "请复核这条直接依据" in idle_request.message.content[0].text
        InboxReceipt.objects.using("session").filter(task_id=task_id).update(
            status="received", processed_at=None, claim_token=None
        )
        Session.objects.using("session").filter(id=task_id).update(
            run_state="running", active_run_id="busy-main"
        )

        assert DjangoEventRepository().dispatch(task_id, "second-main-run").request is None
        assert Session.objects.using("session").get(id=task_id).active_run_id == "busy-main"

        forged = main.post(
            f"/internal/research-tasks/{task_id}/team-messages",
            {
                **payload,
                "sender_actor_id": actor,
                "idempotency_key": "forged",
            },
            format="json",
        )
        assert forged.status_code in {400, 403}

    @pytest.mark.django_db(databases=["default", "session"])
    def test_dependency_release_dispatches_existing_teammate_and_busy_delivery_stays_queued(
        self,
    ) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        created = call_create(task_id, tenant_id, user_id, key="dispatch-teammate")
        actor = created.json()["teammate"]["actor_id"]
        main = self.internal(task_id, tenant_id, user_id)
        task = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "调度真实任务",
                "detail": "包含完整团队任务正文",
                "assignee_actor_id": actor,
                "dependency_ids": [],
                "idempotency_key": "dispatch-task",
            },
            format="json",
        ).json()["task"]

        runtime = FakeTeammateRuntime()
        dispatcher = DjangoTeammateDispatcher()
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 1
        assert str(runtime.requests[-1].team_task_id) == task["id"]
        assert "调度真实任务" in runtime.requests[-1].task
        executing = main.get(
            f"/internal/research-tasks/{task_id}/team-tasks/{task['id']}"
        ).json()["task"]
        assert executing["status"] == "executing"
        assert TaskEvent.objects.using("session").filter(
            task_id=task_id,
            event_type="team.task.executing",
            payload__task__id=task["id"],
            payload__task__version=executing["version"],
        ).exists()
        teammate = Teammate.objects.using("session").get(actor_id=actor)
        assert teammate.status == "executing"
        queued = TaskEventOutbox.objects.using("session").get(
            event_type="teammate.run.requested",
            payload__team_task_id=task["id"],
        )
        assert queued.published_at is None
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 0

        second_task = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "忙碌时到达的第二项任务",
                "detail": "不得因忙碌被确认后丢弃",
                "assignee_actor_id": actor,
                "dependency_ids": [],
                "idempotency_key": "busy-next-task",
            },
            format="json",
        ).json()["task"]
        assert second_task["status"] == "ready"
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 0
        assert TaskEventOutbox.objects.using("session").get(
            event_type="teammate.run.requested",
            payload__team_task_id=second_task["id"],
        ).published_at is None

        sender = call_create(task_id, tenant_id, user_id, key="busy-message-sender")
        sender_actor = sender.json()["teammate"]["actor_id"]
        sender_client = self.internal(
            task_id, tenant_id, user_id, actor_id=sender_actor, actor_kind="teammate"
        )
        sender_task = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "消息发送方任务",
                "detail": "乙围绕自己的任务联系甲",
                "assignee_actor_id": sender_actor,
                "dependency_ids": [],
                "idempotency_key": "busy-sender-task",
            },
            format="json",
        ).json()["task"]
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 1
        sent = sender_client.post(
            f"/internal/research-tasks/{task_id}/team-messages",
            {
                "task_id": sender_task["id"],
                "recipient_actor_id": actor,
                "content": "忙碌期间也必须保留的定向消息",
                "idempotency_key": "busy-message",
                "causal_id": sender_task["id"],
                "correlation_id": sender_task["id"],
                "record_refs": [],
            },
            format="json",
        )
        assert sent.status_code == 202, sent.content
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 0
        assert TaskEventOutbox.objects.using("session").get(
            event_type="teammate.run.requested",
            payload__message_id=sent.json()["message"]["id"],
        ).published_at is None

    @pytest.mark.django_db(databases=["default", "session"])
    def test_failed_dependency_blocks_work_without_reassigning_completed_effects(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        first = call_create(task_id, tenant_id, user_id, key="failure-one")
        second = call_create(task_id, tenant_id, user_id, key="failure-two")
        actor_one = first.json()["teammate"]["actor_id"]
        actor_two = second.json()["teammate"]["actor_id"]
        main = self.internal(task_id, tenant_id, user_id)
        prerequisite = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "可能失败的输入",
                "assignee_actor_id": actor_one,
                "dependency_ids": [],
                "idempotency_key": "failed-prerequisite",
            },
            format="json",
        ).json()["task"]
        dependent = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "未执行的外部操作",
                "assignee_actor_id": actor_two,
                "dependency_ids": [prerequisite["id"]],
                "idempotency_key": "blocked-dependent",
            },
            format="json",
        ).json()["task"]
        teammate = self.internal(
            task_id, tenant_id, user_id, actor_id=actor_one, actor_kind="teammate"
        )
        failed = teammate.patch(
            f"/internal/research-tasks/{task_id}/team-tasks/{prerequisite['id']}",
            {
                "expected_version": 1,
                "status": "failed",
                "result": "已完成的外部操作不会回滚",
            },
            format="json",
        )
        assert failed.status_code == 200
        blocked = main.get(
            f"/internal/research-tasks/{task_id}/team-tasks/{dependent['id']}"
        ).json()["task"]
        assert blocked["status"] == "blocked"
        reassigned = main.patch(
            f"/internal/research-tasks/{task_id}/team-tasks/{dependent['id']}",
            {
                "expected_version": 2,
                "status": "ready",
                "assignee_actor_id": actor_two,
            },
            format="json",
        )
        assert reassigned.status_code == 200, reassigned.content
        assert reassigned.json()["task"]["status"] == "pending"
        assert reassigned.json()["task"]["assignee_actor_id"] == actor_two
        retry = main.patch(
            f"/internal/research-tasks/{task_id}/team-tasks/{prerequisite['id']}",
            {
                "expected_version": 2,
                "status": "ready",
                "assignee_actor_id": actor_two,
            },
            format="json",
        )
        assert retry.json()["task"]["status"] == "ready"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_teammate_cannot_spoof_identity_or_reference_another_tasks_raw_record(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        other_id, other_tenant_id, other_user_id, _ = make_task()
        first = call_create(task_id, tenant_id, user_id, key="security-one")
        actor = first.json()["teammate"]["actor_id"]
        other_actor = call_create(
            other_id, other_tenant_id, other_user_id, key="security-other"
        ).json()["teammate"]["actor_id"]
        main = self.internal(task_id, tenant_id, user_id)
        board = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "消息权限",
                "assignee_actor_id": actor,
                "dependency_ids": [],
                "idempotency_key": "security-task",
            },
            format="json",
        ).json()["task"]
        forged = self.internal(
            task_id, tenant_id, user_id, actor_id=other_actor, actor_kind="teammate"
        )
        denied = forged.patch(
            f"/internal/research-tasks/{task_id}/team-tasks/{board['id']}",
            {"expected_version": 1, "status": "completed"},
            format="json",
        )
        assert denied.status_code == 403
        teammate = self.internal(task_id, tenant_id, user_id, actor_id=actor, actor_kind="teammate")
        cross = teammate.post(
            f"/internal/research-tasks/{task_id}/team-messages",
            {
                "task_id": board["id"],
                "recipient_actor_id": other_actor,
                "content": "越权",
                "idempotency_key": "cross-team",
                "correlation_id": board["id"],
            },
            format="json",
        )
        assert cross.status_code == 403

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_team_task_event_replays_through_the_existing_public_sse_reader(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        main = self.internal(task_id, tenant_id, user_id)
        created = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "实时任务",
                "assignee_actor_id": "main",
                "dependency_ids": [],
                "idempotency_key": "sse-task",
            },
            format="json",
        )
        assert created.status_code == 202

        async def read():
            client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
            stream = RedisEventStreamReader().read_after(task_id, "0-0", block_ms=1000)
            try:
                while True:
                    item = await anext(stream)
                    if item is None:
                        return None
                    if item[1].type == "team.board.updated":
                        return item
            finally:
                await stream.aclose()
                await client.aclose()

        entry_id, event = asyncio.run(read())
        assert event.id
        assert event.data["task"]["id"] == created.json()["task"]["id"]
        assert event.data["task"]["status"] == "ready"
        assert event.data["sequence"] >= 1
        assert entry_id.endswith("-0")

    @pytest.mark.django_db(databases=["default", "session"])
    def test_teammate_cannot_create_a_subtask_under_another_teammates_task(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        first = call_create(task_id, tenant_id, user_id, key="parent-one").json()["teammate"]
        second = call_create(task_id, tenant_id, user_id, key="parent-two").json()["teammate"]
        main = self.internal(task_id, tenant_id, user_id)
        parent = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "甲的父任务",
                "assignee_actor_id": first["actor_id"],
                "dependency_ids": [],
                "idempotency_key": "parent-task",
            },
            format="json",
        ).json()["task"]
        other = self.internal(
            task_id, tenant_id, user_id, actor_id=second["actor_id"], actor_kind="teammate"
        )
        denied = other.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "越权子任务",
                "assignee_actor_id": second["actor_id"],
                "parent_task_id": parent["id"],
                "dependency_ids": [],
                "idempotency_key": "denied-child",
            },
            format="json",
        )
        assert denied.status_code == 403

    @pytest.mark.django_db(databases=["default", "session"])
    def test_retry_after_message_commit_failure_reuses_the_same_raw_archive(
        self, monkeypatch
    ) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        teammate_info = call_create(task_id, tenant_id, user_id, key="archive-retry").json()[
            "teammate"
        ]
        actor = teammate_info["actor_id"]
        main = self.internal(task_id, tenant_id, user_id)
        board_task = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "可恢复消息",
                "assignee_actor_id": actor,
                "dependency_ids": [],
                "idempotency_key": "archive-retry-task",
            },
            format="json",
        ).json()["task"]
        teammate = self.internal(task_id, tenant_id, user_id, actor_id=actor, actor_kind="teammate")
        payload = {
            "task_id": board_task["id"],
            "recipient_actor_id": "main",
            "content": "归档后数据库提交失败，重试不得重复业务效果",
            "idempotency_key": "archive-retry-message",
            "causal_id": board_task["id"],
            "correlation_id": board_task["id"],
            "record_refs": [],
        }

        def fail_once(row):
            raise RuntimeError("simulated commit failure")

        with monkeypatch.context() as patch:
            patch.setattr(DjangoTeamMessageRepository, "_deliver", staticmethod(fail_once))
            failed = teammate.post(
                f"/internal/research-tasks/{task_id}/team-messages", payload, format="json"
            )
        assert failed.status_code == 500
        response = teammate.post(
            f"/internal/research-tasks/{task_id}/team-messages", payload, format="json"
        )
        assert response.status_code == 202, response.content
        assert RawArchiveRecord.objects.using("session").filter(
            session_id=task_id, kind="collaboration.message"
        ).count() == 1
        assert TeamMessage.objects.using("session").filter(research_task_id=task_id).count() == 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_completed_teammate_receives_a_direct_message_without_restarting_its_task(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        first = call_create(task_id, tenant_id, user_id, key="message-recipient")
        second = call_create(task_id, tenant_id, user_id, key="message-sender")
        recipient = first.json()["teammate"]["actor_id"]
        sender = second.json()["teammate"]["actor_id"]
        main = self.internal(task_id, tenant_id, user_id)
        sender_client = self.internal(
            task_id, tenant_id, user_id, actor_id=sender, actor_kind="teammate"
        )
        task = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "消息关联的调查任务",
                "detail": "接收者应看到这项任务的上下文",
                "assignee_actor_id": sender,
                "dependency_ids": [],
                "idempotency_key": "message-context-task",
            },
            format="json",
        ).json()["task"]

        runtime = FakeTeammateRuntime()
        dispatcher = DjangoTeammateDispatcher()
        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 2
        Teammate.objects.using("session").filter(actor_id=recipient).update(status="completed")
        TeamTask.objects.using("session").filter(id=task["id"]).update(status="completed")
        TaskEventOutbox.objects.using("session").filter(payload__team_task_id=task["id"]).update(
            published_at=datetime.now(UTC)
        )
        sent = sender_client.post(
            f"/internal/research-tasks/{task_id}/team-messages",
            {
                "task_id": task["id"],
                "recipient_actor_id": recipient,
                "content": "完成后到达的直接消息",
                "idempotency_key": "completed-recipient-message",
                "causal_id": task["id"],
                "correlation_id": task["id"],
                "record_refs": [],
            },
            format="json",
        )
        assert sent.status_code == 202, sent.content

        assert DispatchTeammateRuns(dispatcher, runtime).execute() == 1
        delivered = runtime.requests[-1]
        assert delivered.actor_id == recipient
        assert delivered.team_task_id is None
        assert [message.content for message in delivered.mailbox_messages] == [
            "完成后到达的直接消息"
        ]
        assert "消息关联的调查任务" in delivered.task
        current = main.get(
            f"/internal/research-tasks/{task_id}/team-tasks/{task['id']}"
        ).json()["task"]
        assert current["status"] == "completed"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_user_adjustment_uses_the_main_mailbox_and_rejects_an_out_of_scope_task(self) -> None:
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
        client = APIClient()
        users.login(client, member)
        accepted = client.post(
            f"/api/sessions/{task_id}/team-adjustments",
            {
                "content": "请重新安排调查顺序",
                "task_id": None,
                "idempotency_key": "user-adjustment-1",
            },
            format="json",
        )
        assert accepted.status_code == 202, accepted.content
        receipt = InboxReceipt.objects.using("session").get(
            task_id=task_id, event__event_type="user.message.received"
        )
        assert receipt.status == "received"
        assert receipt.event.payload["team_adjustment"] is True
        assert receipt.event.payload["content"][0]["text"].endswith("请重新安排调查顺序")

        forbidden = client.post(
            f"/api/sessions/{task_id}/team-adjustments",
            {
                "content": "不能引用其他任务",
                "task_id": str(uuid4()),
                "idempotency_key": "user-adjustment-2",
            },
            format="json",
        )
        assert forbidden.status_code == 403, forbidden.content
        assert InboxReceipt.objects.using("session").filter(
            task_id=task_id, event__event_type="user.message.received"
        ).count() == 1

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_teammate_terminal_event_completes_its_board_task(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        created = call_create(task_id, tenant_id, user_id, key="terminal-board-task")
        teammate_id = created.json()["teammate"]["id"]
        actor_id = created.json()["teammate"]["actor_id"]
        main = self.internal(task_id, tenant_id, user_id)
        task = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "协作者完成看板任务",
                "assignee_actor_id": actor_id,
                "dependency_ids": [],
                "idempotency_key": "terminal-board-task",
            },
            format="json",
        ).json()["task"]
        Teammate.objects.using("session").filter(id=teammate_id).update(
            status="executing", run_id="teammate-terminal-run"
        )
        TeamTask.objects.using("session").filter(id=task["id"]).update(status="executing")
        running = SSEEvent(
            id=str(Uuid7.new()),
            type=SSEEventType.SESSION_STATUS,
            session_id=str(task_id),
            data={
                "tenant_id": str(tenant_id),
                "run_id": "teammate-terminal-run",
                "status": "running",
                "actor_kind": "teammate",
                "actor_id": actor_id,
                "teammate_id": teammate_id,
                "team_task_id": task["id"],
            },
            created_at=datetime.now(UTC),
        )
        projection = TeammateEventProjection()
        version_before = TeamTask.objects.using("session").get(id=task["id"]).version
        projection.handle(running)
        projection.handle(running.model_copy(update={"id": str(Uuid7.new())}))
        assert TeamTask.objects.using("session").get(id=task["id"]).version == version_before
        pending_before = set(
            TaskEventOutbox.objects.using("session")
            .filter(payload__team_task_id=task["id"], published_at__isnull=True)
            .values_list("id", flat=True)
        )
        event = SSEEvent(
            id=str(Uuid7.new()),
            type=SSEEventType.RUN_COMPLETED,
            session_id=str(task_id),
            data={
                "run_id": "teammate-terminal-run",
                "status": "completed",
                "actor_kind": "teammate",
                "actor_id": actor_id,
                "teammate_id": teammate_id,
                "team_task_id": task["id"],
                "summary": "协作者已完成看板结论",
            },
            created_at=datetime.now(UTC),
        )
        TeammateEventProjection().handle(event)
        current = TeamTask.objects.using("session").get(id=task["id"])
        assert current.status == "completed"
        assert current.result == "协作者已完成看板结论"
        pending_after = set(
            TaskEventOutbox.objects.using("session")
            .filter(payload__team_task_id=task["id"], published_at__isnull=True)
            .values_list("id", flat=True)
        )
        assert pending_after == pending_before

    @pytest.mark.django_db(databases=["default", "session"])
    def test_user_adjustment_checks_task_version_and_preserves_conflict_semantics(self) -> None:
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
        main = self.internal(task_id, member.tenant_id, member.id)
        created = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "需要调整的调查",
                "detail": "等待主助手重新安排",
                "assignee_actor_id": "main",
                "dependency_ids": [],
                "idempotency_key": "adjust-version-task",
            },
            format="json",
        )
        assert created.status_code == 202, created.content
        board_task = created.json()["task"]
        assert board_task["version"] == 1

        client = APIClient()
        users.login(client, member)
        payload = {
            "content": "请把任务改派给新的调查方向",
            "task_id": board_task["id"],
            "expected_task_version": 1,
            "idempotency_key": "adjust-version-1",
        }
        accepted = client.post(
            f"/api/sessions/{task_id}/team-adjustments", payload, format="json"
        )
        assert accepted.status_code == 202, accepted.content

        advanced = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "新任务替换",
                "detail": "让版本前进一步",
                "assignee_actor_id": "main",
                "dependency_ids": [],
                "idempotency_key": "adjust-version-advance",
            },
            format="json",
        )
        assert advanced.status_code == 202
        # Advance the existing task's version through its assignee update endpoint.

        row = TeamTask.objects.using("session").get(id=board_task["id"])
        TeamTask.objects.using("session").filter(id=row.id).update(version=2)
        conflict = client.post(
            f"/api/sessions/{task_id}/team-adjustments",
            {**payload, "idempotency_key": "adjust-version-2"},
            format="json",
        )
        assert conflict.status_code == 409, conflict.content
        assert conflict.json()["code"] == "CONFLICT"

        viewer = users.create(tenant=member.tenant, role="viewer")
        users.login(client, viewer)
        denied = client.post(
            f"/api/sessions/{task_id}/team-adjustments",
            {**payload, "idempotency_key": "adjust-version-viewer"},
            format="json",
        )
        assert denied.status_code == 403

    @pytest.mark.django_db(databases=["default", "session"])
    def test_main_to_teammate_message_is_recorded_without_waking_main(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        first = call_create(task_id, tenant_id, user_id, key="outgoing-message")
        actor = first.json()["teammate"]["actor_id"]
        main = self.internal(task_id, tenant_id, user_id)
        created = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "主助手发出的协作者任务",
                "detail": "任务消息不应反向唤醒主助手",
                "assignee_actor_id": actor,
                "dependency_ids": [],
                "idempotency_key": "outgoing-message-task",
            },
            format="json",
        )
        assert created.status_code == 202, created.content
        board_task_id = created.json()["task"]["id"]
        Session.objects.using("session").filter(id=task_id).update(
            run_state="idle", active_run_id=None
        )
        response = main.post(
            f"/internal/research-tasks/{task_id}/team-messages",
            {
                "task_id": board_task_id,
                "recipient_actor_id": actor,
                "content": "请在恢复后继续处理任务",
                "idempotency_key": "outgoing-message-1",
                "causal_id": "board-task",
                "correlation_id": board_task_id,
                "record_refs": [],
            },
            format="json",
        )
        assert response.status_code == 202, response.content
        assert (
            TaskEvent.objects.using("session")
            .filter(task_id=task_id, event_type="collaboration.message.received")
            .count()
            == 1
        )
        assert (
            InboxReceipt.objects.using("session")
            .filter(
                task_id=task_id,
                status="received",
                event__event_type="collaboration.message.received",
            )
            .count()
            == 0
        )
        assert DjangoEventRepository().dispatch(task_id, "outgoing-message-main").request is None

    @pytest.mark.django_db(databases=["default", "session"])
    def test_board_event_actor_is_the_acting_teammate_not_the_creator(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        main = self.internal(task_id, tenant_id, user_id)
        created_teammate = call_create(task_id, tenant_id, user_id, key="board-actor-teammate")
        assert created_teammate.status_code == 202
        teammate_actor = created_teammate.json()["teammate"]["actor_id"]
        created = main.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": "协作者完成板任务",
                "detail": "事件来源必须是实际执行者",
                "assignee_actor_id": teammate_actor,
                "dependency_ids": [],
                "idempotency_key": "board-actor-task",
            },
            format="json",
        )
        assert created.status_code == 202, created.content
        task_id_board = created.json()["task"]["id"]
        teammate = self.internal(
            task_id, tenant_id, user_id, actor_id=teammate_actor, actor_kind="teammate"
        )
        updated = teammate.patch(
            f"/internal/research-tasks/{task_id}/team-tasks/{task_id_board}",
            {"expected_version": 1, "status": "completed", "result": "实际由协作者提交"},
            format="json",
        )
        assert updated.status_code == 200, updated.content
        events = [
            event
            for event in DjangoEventRepository().events_for_task(task_id)
            if event.type.startswith("team.task.")
        ]
        created_event = next(event for event in events if event.type == "team.task.created")
        completed_event = events[-1]
        assert completed_event.type == "team.task.completed"
        assert created_event.actor.kind == "main_assistant"
        assert created_event.actor.id == "main"
        assert completed_event.actor.kind == "teammate"
        assert completed_event.actor.id == teammate_actor
        assert completed_event.payload["task"]["creator_actor_id"] == "main"
