from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import AuditLog as AuditLogRow
from adapter.db.session.models import Message as MessageRow
from adapter.db.session.models import Session as SessionRow
from adapter.events.consumer import EventConsumer
from adapter.runtime.client import HttpAgentRuntimeGateway, RuntimeUnavailable
from application.identity.model import User
from application.session.model import (
    InterruptNotPending,
    RuntimeRateLimited,
    Session,
    SessionBusy,
)
from application.session.use_case import RecordSessionStatus, ResumeInterrupt
from django.contrib.auth.hashers import make_password
from django.db import connections
from django.test import Client, override_settings
from sextans_common import InternalToken
from sextans_contracts import RuntimeCancelRequest, SSEEvent, SSEEventType

TENANT_ID = UUID("0190f000-0000-7000-8000-000000000001")
SESSION_ID = UUID("0190f000-0000-7000-8000-000000000002")


def create_tenant(slug: str | None = None) -> TenantRow:
    return TenantRow.objects.using("default").create(
        name="演示租户", slug=slug or f"demo-{uuid4().hex[:8]}"
    )


def create_user(
    role: str = "member",
    tenant: TenantRow | None = None,
    username: str | None = None,
    password: str | None = None,
) -> UserRow:
    tenant = tenant or create_tenant()
    return UserRow.objects.using("default").create(
        tenant=tenant,
        username=username or f"user-{uuid4().hex[:8]}",
        role=role,
        email=f"{uuid4().hex[:6]}@example.com",
        password_hash=make_password(password) if password else "not-a-real-hash",
    )


def login_client(client: Client, user: UserRow) -> None:
    session = client.session
    session["user_id"] = str(user.id)
    session.save()


def create_session_row(user: UserRow, status: str = "active") -> Session:
    session = Session.create(
        tenant_id=user.tenant_id,
        user_id=user.id,
        stage="molecule",
        title="会话",
        now=datetime.now(UTC),
    )
    if status != "active":
        session = Session(**{**session.__dict__, "status": status})
    DjangoSessionRepository().add(session)
    return session


def post_json(client: Client, url: str, payload: dict, **extra):
    return client.post(url, data=json.dumps(payload), content_type="application/json", **extra)


@pytest.mark.django_db(databases=["default", "session"])
def test_second_message_while_running_returns_409_and_detail_shows_running() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    client = Client()
    login_client(client, member)

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.start_run.return_value = "run-1"
        first = post_json(
            client, "/api/sessions", {"stage": "molecule"}
        )
        session_id = first.json()["session"]["id"]
        sent = post_json(client, f"/api/sessions/{session_id}/messages", {"content": "第一条"})
        assert sent.status_code == 202
        assert sent.json()["run_id"] == "run-1"

        detail = client.get(f"/api/sessions/{session_id}")
        assert detail.status_code == 200
        assert detail.json()["session"]["run_state"] == "running"
        assert detail.json()["session"]["active_run_id"] == "run-1"

        blocked = post_json(client, f"/api/sessions/{session_id}/messages", {"content": "第二条"})
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "CONFLICT"
        assert gateway.return_value.start_run.call_count == 1

    messages = MessageRow.objects.using("session").filter(session_id=session_id)
    assert messages.count() == 1


@pytest.mark.django_db(databases=["default", "session"])
def test_runtime_start_failure_removes_orphan_message_and_returns_session_to_idle() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    client = Client()
    login_client(client, member)
    created = post_json(client, "/api/sessions", {"stage": "molecule"})
    session_id = created.json()["session"]["id"]

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.start_run.side_effect = RuntimeUnavailable("down")
        failed = post_json(client, f"/api/sessions/{session_id}/messages", {"content": "第一条"})
    assert failed.status_code == 502
    assert failed.json()["code"] == "UPSTREAM_UNAVAILABLE"
    assert MessageRow.objects.using("session").filter(session_id=session_id).count() == 0
    detail = client.get(f"/api/sessions/{session_id}")
    assert detail.json()["session"]["run_state"] == "idle"
    assert detail.json()["session"]["active_run_id"] is None

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.start_run.side_effect = SessionBusy("running")
        conflict = post_json(client, f"/api/sessions/{session_id}/messages", {"content": "重发"})
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "CONFLICT"
    assert MessageRow.objects.using("session").filter(session_id=session_id).count() == 0
    assert SessionRow.objects.using("session").get(id=session_id).run_state == "idle"

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.start_run.side_effect = RuntimeRateLimited("too many concurrent runs")
        limited = post_json(client, f"/api/sessions/{session_id}/messages", {"content": "重发"})
    assert limited.status_code == 429
    assert limited.json()["code"] == "RATE_LIMITED"
    assert MessageRow.objects.using("session").filter(session_id=session_id).count() == 0
    assert SessionRow.objects.using("session").get(id=session_id).run_state == "idle"


@pytest.mark.django_db(databases=["default", "session"])
def test_stop_endpoint_cancels_active_run_and_audits() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    DjangoSessionRepository().claim_run(member.tenant_id, session.id, datetime.now(UTC))
    DjangoSessionRepository().set_active_run(
        member.tenant_id, session.id, "run-1", datetime.now(UTC)
    )
    client = Client()
    login_client(client, member)

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.cancel.return_value = True
        response = client.post(f"/api/sessions/{session.id}/stop")
        assert response.status_code == 202
        assert response.json()["cancelled"] is True
        cancel_request = gateway.return_value.cancel.call_args.args[0]
        assert cancel_request.run_id == "run-1"
        assert cancel_request.session_id == session.id

        gateway.return_value.cancel.return_value = False
        idle = client.post(f"/api/sessions/{session.id}/stop")
        assert idle.status_code == 202
        assert idle.json()["cancelled"] is False

    entry = AuditLogRow.objects.using("session").get(action="run.stopped")
    assert str(entry.resource_id) == str(session.id)
    assert entry.detail["run_id"] == "run-1"


@pytest.mark.django_db(databases=["default", "session"])
def test_stop_endpoint_requires_write_permission() -> None:
    tenant = create_tenant()
    owner = create_user("member", tenant)
    viewer = create_user("viewer", tenant)
    session = create_session_row(owner)
    client = Client()
    login_client(client, viewer)
    response = client.post(f"/api/sessions/{session.id}/stop")
    assert response.status_code == 403


class FakeRedis:
    def __init__(self) -> None:
        self.unread: dict[str, list[tuple[str, dict]]] = {}
        self.registry: dict[str, float] = {}
        self.acked: list[tuple[str, tuple[str, ...]]] = []

    def add(self, key: str, entry_id: str, fields: dict) -> None:
        self.unread.setdefault(key, []).append((entry_id, fields))
        self.registry[key] = float("inf")

    def scan_iter(self, match: str | None = None):
        return list(self.unread.keys())

    def zadd(self, name: str, mapping: dict[str, float]) -> int:
        self.registry.update(mapping)
        return len(mapping)

    def zremrangebyscore(self, name: str, min: float | str, max: float | str) -> int:
        return 0

    def zrangebyscore(self, name: str, min: float | str, max: float | str) -> list[str]:
        return list(self.registry)

    def zrem(self, name: str, *members: str) -> int:
        for member in members:
            self.registry.pop(member, None)
        return len(members)

    def exists(self, key: str) -> int:
        return int(key in self.registry)

    def xgroup_create(self, key: str, group: str, id: str = "0", mkstream: bool = False):
        return True

    def xreadgroup(self, group, consumer, streams, count=None, block=None):
        response = []
        for key in streams:
            entries = self.unread.pop(key, [])
            if entries:
                response.append((key, entries))
        return response

    def xautoclaim(self, key, group, consumer, min_idle_time, start_id="0-0", count=None):
        return ("0-0", [], [])

    def xack(self, key: str, group: str, *ids: str) -> int:
        self.acked.append((key, ids))
        return len(ids)


class FakeAudit:
    def __init__(self) -> None:
        self.entries: list[Any] = []

    def record(self, **kwargs) -> None:
        self.entries.append(SimpleNamespace(**kwargs))


def make_event(
    event_type: SSEEventType,
    data: dict,
    event_id: str = "evt-1",
    session_id: UUID = SESSION_ID,
) -> SSEEvent:
    return SSEEvent(
        id=event_id,
        type=event_type,
        session_id=str(session_id),
        data=data,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.mark.django_db(databases=["default", "session"])
def test_consumer_persists_cancelled_message_and_updates_session_state() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    repo.claim_run(member.tenant_id, session.id, datetime.now(UTC))
    repo.set_active_run(member.tenant_id, session.id, "run-1", datetime.now(UTC))

    stream = f"session:{session.id}:events"
    redis = FakeRedis()
    redis.add(
        stream,
        "1700000000000-0",
        {
            "event": make_event(
                SSEEventType.MESSAGE_COMPLETED,
                {
                    "run_id": "run-1",
                    "tenant_id": str(member.tenant_id),
                    "role": "assistant",
                    "content": [{"type": "text", "text": "部分输出"}],
                    "status": "cancelled",
                },
                "evt-cancelled",
                session_id=session.id,
            ).model_dump_json()
        },
    )
    redis.add(
        stream,
        "1700000000001-0",
        {
            "event": make_event(
                SSEEventType.SESSION_STATUS,
                {"tenant_id": str(member.tenant_id), "run_id": "run-1", "status": "idle"},
                "evt-idle",
                session_id=session.id,
            ).model_dump_json()
        },
    )
    audit = FakeAudit()
    consumer = EventConsumer(group="test-group", client=redis, audit=audit, claim_idle_ms=0)
    assert consumer.poll_once(block_ms=0) == 2

    row = MessageRow.objects.using("session").get(session_id=session.id)
    assert row.status == "cancelled"
    assert row.content == [{"type": "text", "text": "部分输出"}]
    assert row.event_id == "evt-cancelled"
    session_row = SessionRow.objects.using("session").get(id=session.id)
    assert session_row.run_state == "idle"
    assert session_row.active_run_id is None
    assert session_row.last_event_id == "1700000000000-0"


@pytest.mark.django_db(databases=["default", "session"])
def test_consumer_error_event_returns_session_to_idle_and_audits() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    repo.claim_run(member.tenant_id, session.id, datetime.now(UTC))
    repo.set_active_run(member.tenant_id, session.id, "run-1", datetime.now(UTC))

    stream = f"session:{session.id}:events"
    redis = FakeRedis()
    redis.add(
        stream,
        "1700000000000-0",
        {
            "event": make_event(
                SSEEventType.ERROR,
                {
                    "run_id": "run-1",
                    "tenant_id": str(member.tenant_id),
                    "code": "TIMEOUT",
                    "message": "回复生成超时，请重试",
                },
                "evt-error",
                session_id=session.id,
            ).model_dump_json()
        },
    )
    audit = FakeAudit()
    consumer = EventConsumer(group="test-group", client=redis, audit=audit, claim_idle_ms=0)
    assert consumer.poll_once(block_ms=0) == 1

    session_row = SessionRow.objects.using("session").get(id=session.id)
    assert session_row.run_state == "idle"
    assert session_row.active_run_id is None
    assert audit.entries[0].action == "run.failed"
    assert audit.entries[0].outcome == "error"
    assert audit.entries[0].detail == {"run_id": "run-1", "code": "TIMEOUT"}

    # User can resend once the session is idle again.
    repo.claim_run(member.tenant_id, session.id, datetime.now(UTC))


@pytest.mark.django_db(databases=["default", "session"])
def test_consumer_interrupt_requested_status_marks_session_interrupted() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    repo.claim_run(member.tenant_id, session.id, datetime.now(UTC), run_id="run-1")

    stream = f"session:{session.id}:events"
    redis = FakeRedis()
    redis.add(
        stream,
        "1700000000000-0",
        {
            "event": make_event(
                SSEEventType.SESSION_STATUS,
                {
                    "tenant_id": str(member.tenant_id),
                    "run_id": "run-1",
                    "status": "interrupted",
                },
                "evt-interrupted",
                session_id=session.id,
            ).model_dump_json()
        },
    )
    consumer = EventConsumer(
        group="test-group", client=redis, audit=FakeAudit(), claim_idle_ms=0
    )
    assert consumer.poll_once(block_ms=0) == 1
    session_row = SessionRow.objects.using("session").get(id=session.id)
    assert session_row.run_state == "interrupted"



@pytest.mark.django_db(databases=["default", "session"])
def test_consumer_ignores_redelivered_status_and_error_from_old_run() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    repo.claim_run(member.tenant_id, session.id, datetime.now(UTC))
    repo.set_active_run(member.tenant_id, session.id, "run-2", datetime.now(UTC))

    stream = f"session:{session.id}:events"
    redis = FakeRedis()
    redis.add(
        stream,
        "1700000000000-0",
        {
            "event": make_event(
                SSEEventType.SESSION_STATUS,
                {"tenant_id": str(member.tenant_id), "run_id": "run-1", "status": "idle"},
                "evt-old-idle",
                session_id=session.id,
            ).model_dump_json()
        },
    )
    redis.add(
        stream,
        "1700000000001-0",
        {
            "event": make_event(
                SSEEventType.ERROR,
                {
                    "run_id": "run-1",
                    "tenant_id": str(member.tenant_id),
                    "code": "TIMEOUT",
                    "message": "回复生成超时，请重试",
                },
                "evt-old-error",
                session_id=session.id,
            ).model_dump_json()
        },
    )
    consumer = EventConsumer(
        group="test-group", client=redis, audit=FakeAudit(), claim_idle_ms=0
    )
    assert consumer.poll_once(block_ms=0) == 2

    session_row = SessionRow.objects.using("session").get(id=session.id)
    assert session_row.run_state == "running"
    assert session_row.active_run_id == "run-2"

    redis.add(
        stream,
        "1700000000002-0",
        {
            "event": make_event(
                SSEEventType.SESSION_STATUS,
                {"tenant_id": str(member.tenant_id), "run_id": "run-2", "status": "idle"},
                "evt-new-idle",
                session_id=session.id,
            ).model_dump_json()
        },
    )
    assert consumer.poll_once(block_ms=0) == 1
    session_row.refresh_from_db(using="session")
    assert session_row.run_state == "idle"
    assert session_row.active_run_id is None

def test_runtime_gateway_cancel_sends_scope_and_maps_errors() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(
            {
                "url": str(request.url),
                "json": json.loads(request.content),
                "headers": request.headers,
            }
        )
        return httpx.Response(200, json={"cancelled": True, "run_id": "run-1"})

    request = RuntimeCancelRequest(
        session_id=SESSION_ID,
        tenant_id=TENANT_ID,
        user_id=uuid4(),
        run_id="run-1",
        request_id="req-1",
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    gateway = HttpAgentRuntimeGateway(base_url="http://runtime", secret="s" * 32, client=client)
    cancelled = gateway.cancel(request)
    assert cancelled is True
    assert captured["url"] == f"http://runtime/internal/sessions/{SESSION_ID}/cancel"
    assert captured["json"]["run_id"] == "run-1"
    token = captured["headers"]["Authorization"].removeprefix("Bearer ")

    claims = InternalToken.verify(token, secret="s" * 32, required_scope="runtime:cancel")
    assert claims["tenant_id"] == str(TENANT_ID)

    def offline(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=_request)

    offline_client = httpx.Client(transport=httpx.MockTransport(offline))
    with pytest.raises(RuntimeUnavailable):
        HttpAgentRuntimeGateway(
            base_url="http://runtime", secret="s" * 32, client=offline_client
        ).cancel(request)


@pytest.mark.django_db(databases=["default", "session"])
def test_session_title_over_limit_returns_400_envelope() -> None:
    member = create_user("member")
    client = Client()
    login_client(client, member)
    response = post_json(
        client,
        "/api/sessions",
        {"stage": "molecule", "title": "x" * 201},
        HTTP_X_REQUEST_ID="req-title",
    )
    assert response.status_code == 400
    payload = response.json()
    assert payload["code"] == "INVALID_INPUT"
    assert payload["request_id"] == "req-title"
    assert SessionRow.objects.using("session").count() == 0


@pytest.mark.django_db(databases=["default", "session"])
def test_message_content_over_limit_returns_400_envelope() -> None:
    member = create_user("member")
    session = create_session_row(member)
    client = Client()
    login_client(client, member)
    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        response = post_json(
            client,
            f"/api/sessions/{session.id}/messages",
            {"content": "x" * 10001},
            HTTP_X_REQUEST_ID="req-msg",
        )
    assert response.status_code == 400
    payload = response.json()
    assert payload["code"] == "INVALID_INPUT"
    assert payload["request_id"] == "req-msg"
    gateway.return_value.start_run.assert_not_called()
    assert MessageRow.objects.using("session").filter(session_id=session.id).count() == 0


@pytest.mark.django_db(databases=["default", "session"])
@override_settings(MAX_SESSION_TITLE_LENGTH=5, MAX_MESSAGE_CONTENT_LENGTH=5)
def test_length_limits_follow_settings() -> None:
    member = create_user("member")
    client = Client()
    login_client(client, member)

    too_long_title = post_json(
        client, "/api/sessions", {"stage": "molecule", "title": "123456"}
    )
    assert too_long_title.status_code == 400
    assert too_long_title.json()["code"] == "INVALID_INPUT"

    created = post_json(
        client, "/api/sessions", {"stage": "molecule", "title": "12345"}
    )
    assert created.status_code == 201
    session_id = created.json()["session"]["id"]

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.start_run.return_value = "run-1"
        too_long = post_json(
            client, f"/api/sessions/{session_id}/messages", {"content": "123456"}
        )
        assert too_long.status_code == 400
        assert too_long.json()["code"] == "INVALID_INPUT"

        blocks_too_long = post_json(
            client,
            f"/api/sessions/{session_id}/messages",
            {"content": [{"type": "text", "text": "123"}, {"type": "text", "text": "456"}]},
        )
        assert blocks_too_long.status_code == 400

        accepted = post_json(
            client, f"/api/sessions/{session_id}/messages", {"content": "12345"}
        )
        assert accepted.status_code == 202
        assert gateway.return_value.start_run.call_count == 1


@pytest.mark.django_db(databases=["default", "session"])
def test_claim_run_reclaims_expired_lease_and_status_event_refreshes_it() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    now = datetime.now(UTC)
    repo.claim_run(member.tenant_id, session.id, now)
    with pytest.raises(SessionBusy):
        repo.claim_run(member.tenant_id, session.id, now, stale_before=now - timedelta(minutes=5))

    refreshed = repo.set_run_state(
        member.tenant_id, session.id, "running", now + timedelta(seconds=10)
    )
    assert refreshed is not None
    assert refreshed.run_claimed_at == now + timedelta(seconds=10)
    with pytest.raises(SessionBusy):
        repo.claim_run(member.tenant_id, session.id, now, stale_before=now + timedelta(seconds=5))

    reclaimed = repo.claim_run(
        member.tenant_id, session.id, now, stale_before=now + timedelta(seconds=20)
    )
    assert reclaimed.run_state == "running"
    assert reclaimed.active_run_id is None
    assert reclaimed.run_claimed_at == now


@pytest.mark.django_db(databases=["default", "session"])
def test_stale_running_session_is_reclaimed_by_next_message() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    stale = datetime.now(UTC) - timedelta(hours=1)
    repo.claim_run(member.tenant_id, session.id, stale)
    SessionRow.objects.using("session").filter(id=session.id).update(
        active_run_id="run-dead", run_claimed_at=stale
    )
    client = Client()
    login_client(client, member)

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.start_run.return_value = "run-new"
        sent = post_json(client, f"/api/sessions/{session.id}/messages", {"content": "重试"})
    assert sent.status_code == 202
    assert sent.json()["run_id"] == "run-new"
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "running"
    assert row.active_run_id == "run-new"
    assert row.run_claimed_at is not None
    assert row.run_claimed_at > stale
    assert MessageRow.objects.using("session").filter(session_id=session.id).count() == 1


@pytest.mark.django_db(databases=["default", "session"])
def test_fresh_running_session_is_not_reclaimed_by_next_message() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    repo.claim_run(member.tenant_id, session.id, datetime.now(UTC))
    repo.set_active_run(member.tenant_id, session.id, "run-live", datetime.now(UTC))
    client = Client()
    login_client(client, member)

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        blocked = post_json(client, f"/api/sessions/{session.id}/messages", {"content": "第二条"})
    assert blocked.status_code == 409
    gateway.return_value.start_run.assert_not_called()
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.active_run_id == "run-live"


@pytest.mark.django_db(databases=["default", "session"])
def test_stop_endpoint_releases_run_when_runtime_lost_inflight_run() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    repo.claim_run(member.tenant_id, session.id, datetime.now(UTC))
    repo.set_active_run(member.tenant_id, session.id, "run-1", datetime.now(UTC))
    client = Client()
    login_client(client, member)

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.cancel.return_value = False
        response = client.post(f"/api/sessions/{session.id}/stop")
        assert response.status_code == 202
        assert response.json()["cancelled"] is False

        gateway.return_value.start_run.return_value = "run-2"
        sent = post_json(client, f"/api/sessions/{session.id}/messages", {"content": "重发"})
        assert sent.status_code == 202
        assert sent.json()["run_id"] == "run-2"

    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "running"
    assert row.active_run_id == "run-2"
    assert AuditLogRow.objects.using("session").filter(action="run.stopped").count() == 0


@pytest.mark.django_db(databases=["default", "session"])
def test_stop_endpoint_cancels_interrupted_session() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    repo.claim_run(member.tenant_id, session.id, datetime.now(UTC))
    repo.set_active_run(member.tenant_id, session.id, "run-1", datetime.now(UTC))
    repo.set_run_state(member.tenant_id, session.id, "interrupted", datetime.now(UTC))
    client = Client()
    login_client(client, member)

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.cancel.return_value = False
        response = client.post(f"/api/sessions/{session.id}/stop")
    assert response.status_code == 202
    assert response.json()["cancelled"] is False
    cancel_request = gateway.return_value.cancel.call_args.args[0]
    assert cancel_request.run_id == "run-1"
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "idle"
    assert row.active_run_id is None
    assert row.run_claimed_at is None

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.start_run.return_value = "run-2"
        sent = post_json(client, f"/api/sessions/{session.id}/messages", {"content": "新消息"})
    assert sent.status_code == 202


@pytest.mark.django_db(databases=["default", "session"])
def test_resume_does_not_overwrite_fast_failed_session_back_to_running() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    repo.claim_run(member.tenant_id, session.id, datetime.now(UTC))
    repo.set_active_run(member.tenant_id, session.id, "run-1", datetime.now(UTC))
    repo.set_run_state(member.tenant_id, session.id, "interrupted", datetime.now(UTC))
    client = Client()
    login_client(client, member)

    def fast_fail(_request, _key: str) -> str:
        repo.set_run_state(member.tenant_id, session.id, "idle", datetime.now(UTC))
        return "run-2"

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.resume.side_effect = fast_fail
        response = client.post(
            f"/api/sessions/{session.id}/interrupts/gate-1/resume",
            data=json.dumps({"action": "confirm"}),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="idem-1",
        )
    assert response.status_code == 202
    assert response.json()["run_id"] == "run-2"
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "idle"
    assert row.active_run_id is None


class BlockingResumeRuntime:
    """Test double that holds the first resume in flight so a rival can race it."""

    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()
        self.keys: list[str] = []
        self._lock = Lock()

    def start_run(self, _request):
        raise AssertionError("start_run should not be called")

    def resume(self, _request, idempotency_key: str) -> str:
        with self._lock:
            self.keys.append(idempotency_key)
        self.started.set()
        self.release.wait(timeout=3)
        return "run-2"

    def cancel(self, _request) -> bool:
        return False


@pytest.mark.django_db(transaction=True, databases=["default", "session"])
def test_concurrent_resume_requests_only_call_runtime_once() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    now = datetime.now(UTC)
    repo.claim_run(member.tenant_id, session.id, now)
    repo.set_active_run(member.tenant_id, session.id, "run-1", now)
    repo.set_run_state(member.tenant_id, session.id, "interrupted", now)
    user = User(
        id=member.id,
        tenant_id=member.tenant_id,
        username=member.username,
        role=member.role,
        password_hash=member.password_hash,
    )
    runtime = BlockingResumeRuntime()
    barrier = Barrier(2)

    def attempt(key: str) -> str:
        barrier.wait(timeout=10)
        try:
            return ResumeInterrupt(repo, runtime).execute(
                user, session.id, "gate-1", "confirm", None, key, f"req-{key}"
            )
        except InterruptNotPending:
            return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt, key) for key in ("idem-a", "idem-b")]
        assert runtime.started.wait(timeout=10)
        done = next(as_completed(futures, timeout=10))
        outcomes = [done.result()]
        runtime.release.set()
        outcomes.extend(future.result(timeout=10) for future in futures if future is not done)

    assert sorted(outcomes) == ["conflict", "run-2"]
    assert len(runtime.keys) == 1
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "running"
    assert row.active_run_id == "run-2"


@pytest.mark.django_db(databases=["default", "session"])
def test_duplicate_resume_with_new_key_returns_409_without_second_runtime_call() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    now = datetime.now(UTC)
    repo.claim_run(member.tenant_id, session.id, now)
    repo.set_active_run(member.tenant_id, session.id, "run-1", now)
    repo.set_run_state(member.tenant_id, session.id, "interrupted", now)
    client = Client()
    login_client(client, member)
    url = f"/api/sessions/{session.id}/interrupts/gate-1/resume"

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.resume.return_value = "run-2"
        first = client.post(
            url,
            data=json.dumps({"action": "confirm"}),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="idem-1",
        )
        second = client.post(
            url,
            data=json.dumps({"action": "confirm"}),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="idem-2",
        )

    assert first.status_code == 202
    assert first.json()["run_id"] == "run-2"
    assert second.status_code == 409
    assert second.json()["code"] == "CONFLICT"
    assert gateway.return_value.resume.call_count == 1
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "running"
    assert row.active_run_id == "run-2"


@pytest.mark.django_db(databases=["default", "session"])
def test_duplicate_resume_with_same_key_returns_same_run_id_idempotently() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    now = datetime.now(UTC)
    repo.claim_run(member.tenant_id, session.id, now)
    repo.set_active_run(member.tenant_id, session.id, "run-1", now)
    repo.set_run_state(member.tenant_id, session.id, "interrupted", now)
    client = Client()
    login_client(client, member)
    url = f"/api/sessions/{session.id}/interrupts/gate-1/resume"

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.resume.return_value = "run-2"
        first = client.post(
            url,
            data=json.dumps({"action": "confirm"}),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="idem-1",
        )
        second = client.post(
            url,
            data=json.dumps({"action": "confirm"}),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="idem-1",
        )

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["run_id"] == second.json()["run_id"] == "run-2"
    assert gateway.return_value.resume.call_count == 1
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "running"
    assert row.active_run_id == "run-2"
    assert AuditLogRow.objects.using("session").filter(action="review.decided").count() == 1


@pytest.mark.django_db(databases=["default", "session"])
def test_redelivered_old_run_events_are_ignored_during_claim_window() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    now = datetime.now(UTC)
    repo.claim_run(member.tenant_id, session.id, now)
    assert SessionRow.objects.using("session").get(id=session.id).active_run_id is None
    use_case = RecordSessionStatus(repo)

    use_case.execute(member.tenant_id, session.id, "idle", run_id="run-old")
    use_case.execute(member.tenant_id, session.id, "running", run_id="run-old")
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "running"
    assert row.active_run_id is None

    repo.set_active_run(member.tenant_id, session.id, "run-new", now)
    use_case.execute(member.tenant_id, session.id, "idle", run_id="run-old")
    use_case.execute(member.tenant_id, session.id, "running", run_id="run-old")
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "running"
    assert row.active_run_id == "run-new"

    use_case.execute(member.tenant_id, session.id, "running", run_id="run-new")
    use_case.execute(member.tenant_id, session.id, "idle", run_id="run-new")
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "idle"
    assert row.active_run_id is None

    use_case.execute(member.tenant_id, session.id, "running", run_id="run-old")
    use_case.execute(member.tenant_id, session.id, "idle", run_id="run-old")
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "idle"
    assert row.active_run_id is None


@pytest.mark.django_db(databases=["default", "session"])
def test_consumer_ignores_old_run_events_in_claim_window_and_on_idle_session() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    repo = DjangoSessionRepository()
    now = datetime.now(UTC)
    repo.claim_run(member.tenant_id, session.id, now)
    stream = f"session:{session.id}:events"
    redis = FakeRedis()

    def add_status(entry_id: str, run_id: str, status: str) -> None:
        redis.add(
            stream,
            entry_id,
            {
                "event": make_event(
                    SSEEventType.SESSION_STATUS,
                    {
                        "tenant_id": str(member.tenant_id),
                        "run_id": run_id,
                        "status": status,
                    },
                    f"evt-{entry_id}",
                    session_id=session.id,
                ).model_dump_json()
            },
        )

    add_status("1700000000000-0", "run-old", "idle")
    add_status("1700000000001-0", "run-old", "running")
    redis.add(
        stream,
        "1700000000002-0",
        {
            "event": make_event(
                SSEEventType.ERROR,
                {
                    "run_id": "run-old",
                    "tenant_id": str(member.tenant_id),
                    "code": "TIMEOUT",
                    "message": "回复生成超时，请重试",
                },
                "evt-old-error",
                session_id=session.id,
            ).model_dump_json()
        },
    )
    consumer = EventConsumer(
        group="test-group", client=redis, audit=FakeAudit(), claim_idle_ms=0
    )
    assert consumer.poll_once(block_ms=0) == 3
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "running"
    assert row.active_run_id is None

    repo.set_active_run(member.tenant_id, session.id, "run-new", now)
    add_status("1700000000003-0", "run-new", "running")
    add_status("1700000000004-0", "run-new", "idle")
    assert consumer.poll_once(block_ms=0) == 2
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "idle"
    assert row.active_run_id is None

    add_status("1700000000005-0", "run-old", "running")
    assert consumer.poll_once(block_ms=0) == 1
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.run_state == "idle"
    assert row.active_run_id is None
