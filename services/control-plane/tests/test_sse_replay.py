from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.events.redis_stream import RedisEventStreamReader
from application.session.model import Session
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.test import Client
from sextans_common import SessionEventStream
from sextans_contracts import SSEEvent, SSEEventType


def create_user() -> UserRow:
    tenant = TenantRow.objects.using("default").create(name="demo", slug=f"demo-{uuid4().hex[:8]}")
    return UserRow.objects.using("default").create(
        tenant=tenant,
        username=f"user-{uuid4().hex[:8]}",
        role="member",
        email=f"{uuid4().hex[:6]}@example.com",
        password_hash=make_password("demo1234"),
    )


def login_client(client: Client, user: UserRow) -> None:
    session = client.session
    session["user_id"] = str(user.id)
    session.save()


def create_session_row(user: UserRow) -> Session:
    session = Session.create(
        tenant_id=user.tenant_id,
        user_id=user.id,
        stage="molecule",
        title="会话",
        now=datetime.now(UTC),
    )
    DjangoSessionRepository().add(session)
    return session


def make_event(event_id: str, delta: str) -> SSEEvent:
    return SSEEvent(
        id=event_id,
        type=SSEEventType.MESSAGE_DELTA,
        session_id="s1",
        data={"run_id": "run-1", "delta": delta},
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


async def test_redis_reader_replays_events_after_last_event_id() -> None:
    import redis.asyncio as aioredis

    client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    session_id = uuid4()
    key = SessionEventStream.key(session_id)
    try:
        await client.delete(key)
        first = await client.xadd(key, {"event": make_event("e1", "你").model_dump_json()})
        second = await client.xadd(key, {"event": make_event("e2", "好").model_dump_json()})
        third = await client.xadd(key, {"event": make_event("e3", "！").model_dump_json()})

        reader = RedisEventStreamReader()
        stream = reader.read_after(session_id, second, block_ms=50)
        entry_id, event = await anext(stream)
        await stream.aclose()
        assert entry_id == third
        assert event.id == "e3"
        assert event.data["delta"] == "！"

        # Replaying from the first event yields the remaining two in order.
        stream = reader.read_after(session_id, first, block_ms=50)
        first_item = await anext(stream)
        second_item = await anext(stream)
        await stream.aclose()
        assert [first_item[0], second_item[0]] == [second, third]
    finally:
        await client.delete(key)
        await client.aclose()


async def test_redis_reader_tails_new_events_after_dollar_cursor() -> None:
    import redis.asyncio as aioredis

    client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    session_id = uuid4()
    key = SessionEventStream.key(session_id)
    try:
        await client.delete(key)
        reader = RedisEventStreamReader()
        stream = reader.read_after(session_id, "$", block_ms=50)
        assert await anext(stream) is None
        entry_id = await client.xadd(key, {"event": make_event("e1", "新输出").model_dump_json()})
        got_id, event = await anext(stream)
        await stream.aclose()
        assert got_id == entry_id
        assert event.data["delta"] == "新输出"
    finally:
        await client.delete(key)
        await client.aclose()


class FakeEventReader:
    def __init__(self) -> None:
        self.calls: list[tuple[UUID, str, int]] = []

    def read_after(self, session_id: UUID, after_id: str, block_ms: int):
        self.calls.append((session_id, after_id, block_ms))

        async def iterate():
            yield "11-0", make_event("e2", "继续输出")

        return iterate()


def read_stream(response) -> str:
    async def collect() -> str:
        chunks = [chunk async for chunk in response.streaming_content]
        return b"".join(
            chunk if isinstance(chunk, bytes) else chunk.encode() for chunk in chunks
        ).decode()

    return asyncio.run(collect())


@pytest.mark.django_db(databases=["default", "session"])
def test_sse_endpoint_replays_from_last_event_id_header() -> None:
    user = create_user()
    session = create_session_row(user)
    client = Client()
    login_client(client, user)
    reader = FakeEventReader()

    from unittest.mock import patch

    with patch("adapter.web.views.RedisEventStreamReader", return_value=reader):
        response = client.get(
            f"/api/sessions/{session.id}/events", HTTP_LAST_EVENT_ID="10-0"
        )
        assert response.status_code == 200
        assert response["Content-Type"] == "text/event-stream"
        assert response["X-Accel-Buffering"] == "no"
        body = read_stream(response)

    assert reader.calls[0][0] == session.id
    assert reader.calls[0][1] == "10-0"
    assert body.startswith("id: 11-0\ndata: ")
    payload = json.loads(body.split("data: ", 1)[1].strip())
    assert payload["type"] == "message.delta"
    assert payload["data"]["delta"] == "继续输出"


@pytest.mark.django_db(databases=["default", "session"])
def test_sse_endpoint_accepts_after_query_and_defaults_to_dollar() -> None:
    user = create_user()
    session = create_session_row(user)
    client = Client()
    login_client(client, user)
    from unittest.mock import patch

    reader = FakeEventReader()
    with patch("adapter.web.views.RedisEventStreamReader", return_value=reader):
        response = client.get(f"/api/sessions/{session.id}/events?after=9-0")
        _ = read_stream(response)
        assert reader.calls[0][1] == "9-0"
        response = client.get(f"/api/sessions/{session.id}/events")
        _ = read_stream(response)
        assert reader.calls[1][1] == "$"
