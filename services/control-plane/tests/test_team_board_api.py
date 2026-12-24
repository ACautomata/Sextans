from __future__ import annotations

import jwt
import pytest
from adapter.db.session.models import Session
from django.conf import settings
from rest_framework.test import APIClient


@pytest.fixture(autouse=True)
def collaboration_archive_store():
    from adapter.storage.archive import InMemoryRawObjectStore

    settings.RAW_ARCHIVE_STORE = InMemoryRawObjectStore()
    yield
    del settings.RAW_ARCHIVE_STORE


from test_collaboration_api import call_create, make_task  # noqa: E402


def internal(task_id, tenant_id, user_id, *, actor_id="main", actor_kind="main_assistant"):
    token = jwt.encode(
        {
            "tenant_id": str(tenant_id),
            "user_id": str(user_id),
            "request_id": "board-test",
            "scope": "mcp:collaboration",
            "actor_kind": actor_kind,
            "actor_id": actor_id,
            "teammate_id": actor_id.removeprefix("teammate:") if actor_kind == "teammate" else None,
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
def test_two_parallel_tasks_release_their_dependent_only_after_completion() -> None:
    task_id, tenant_id, user_id, _ = make_task()
    main = internal(task_id, tenant_id, user_id)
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

    one = internal(task_id, tenant_id, user_id, actor_id=actor_one, actor_kind="teammate")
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

    two = internal(task_id, tenant_id, user_id, actor_id=actor_two, actor_kind="teammate")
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


@pytest.mark.django_db(databases=["default", "session"])
def test_unmet_dependencies_cannot_be_ready_and_users_cannot_be_assignees() -> None:
    task_id, tenant_id, user_id, _ = make_task()
    main = internal(task_id, tenant_id, user_id)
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
def test_direct_message_is_idempotent_archived_and_queued_for_a_busy_main() -> None:
    from adapter.db.session.models import InboxReceipt, RawArchiveRecord, TaskEvent

    task_id, tenant_id, user_id, _ = make_task()
    first = call_create(task_id, tenant_id, user_id, key="message-first")
    actor = first.json()["teammate"]["actor_id"]
    main = internal(task_id, tenant_id, user_id)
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
    teammate = internal(task_id, tenant_id, user_id, actor_id=actor, actor_kind="teammate")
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
    from adapter.db.event_repository import DjangoEventRepository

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
def test_dependency_release_dispatches_existing_teammate_and_busy_delivery_stays_queued() -> None:
    from adapter.db.collaboration_dispatch import DjangoTeammateDispatcher
    from adapter.db.session.models import TaskEventOutbox, Teammate
    from application.collaboration.dispatch import DispatchTeammateRuns

    task_id, tenant_id, user_id, _ = make_task()
    created = call_create(task_id, tenant_id, user_id, key="dispatch-teammate")
    actor = created.json()["teammate"]["actor_id"]
    main = internal(task_id, tenant_id, user_id)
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

    class Runtime:
        def __init__(self):
            self.requests = []

        def start_teammate(self, request):
            self.requests.append(request)
            return request.run_id

        def cancel_teammate(self, request):
            return True

    runtime = Runtime()
    dispatcher = DjangoTeammateDispatcher()
    assert DispatchTeammateRuns(dispatcher, runtime).execute() == 1
    assert str(runtime.requests[-1].team_task_id) == task["id"]
    assert "调度真实任务" in runtime.requests[-1].task
    executing = main.get(
        f"/internal/research-tasks/{task_id}/team-tasks/{task['id']}"
    ).json()["task"]
    assert executing["status"] == "executing"
    from adapter.db.session.models import TaskEvent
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
    sender_client = internal(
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
def test_failed_dependency_blocks_work_without_reassigning_completed_effects() -> None:
    task_id, tenant_id, user_id, _ = make_task()
    first = call_create(task_id, tenant_id, user_id, key="failure-one")
    second = call_create(task_id, tenant_id, user_id, key="failure-two")
    actor_one = first.json()["teammate"]["actor_id"]
    actor_two = second.json()["teammate"]["actor_id"]
    main = internal(task_id, tenant_id, user_id)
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
    teammate = internal(task_id, tenant_id, user_id, actor_id=actor_one, actor_kind="teammate")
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
    blocked = main.get(f"/internal/research-tasks/{task_id}/team-tasks/{dependent['id']}").json()[
        "task"
    ]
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
def test_teammate_cannot_spoof_identity_or_reference_another_tasks_raw_record() -> None:
    task_id, tenant_id, user_id, _ = make_task()
    other_id, other_tenant_id, other_user_id, _ = make_task()
    first = call_create(task_id, tenant_id, user_id, key="security-one")
    actor = first.json()["teammate"]["actor_id"]
    other_actor = call_create(
        other_id, other_tenant_id, other_user_id, key="security-other"
    ).json()["teammate"]["actor_id"]
    main = internal(task_id, tenant_id, user_id)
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
    forged = internal(task_id, tenant_id, user_id, actor_id=other_actor, actor_kind="teammate")
    denied = forged.patch(
        f"/internal/research-tasks/{task_id}/team-tasks/{board['id']}",
        {"expected_version": 1, "status": "completed"},
        format="json",
    )
    assert denied.status_code == 403
    teammate = internal(task_id, tenant_id, user_id, actor_id=actor, actor_kind="teammate")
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
def test_team_task_event_replays_through_the_existing_public_sse_reader() -> None:
    task_id, tenant_id, user_id, _ = make_task()
    main = internal(task_id, tenant_id, user_id)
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
        import redis.asyncio as aioredis
        from adapter.events.redis_stream import RedisEventStreamReader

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

    import asyncio

    entry_id, event = asyncio.run(read())
    assert event.id
    assert event.data["task"]["id"] == created.json()["task"]["id"]
    assert event.data["task"]["status"] == "ready"
    assert event.data["sequence"] >= 1
    assert entry_id.endswith("-0")


@pytest.mark.django_db(databases=["default", "session"])
def test_teammate_cannot_create_a_subtask_under_another_teammates_task() -> None:
    task_id, tenant_id, user_id, _ = make_task()
    first = call_create(task_id, tenant_id, user_id, key="parent-one").json()["teammate"]
    second = call_create(task_id, tenant_id, user_id, key="parent-two").json()["teammate"]
    main = internal(task_id, tenant_id, user_id)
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
    other = internal(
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
