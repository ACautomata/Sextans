from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
import redis.asyncio as aioredis
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.events.redis_stream import RedisEventStreamReader
from application.session.model import InvalidSessionInput, Session
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.test import Client
from sextans.common import SessionEventStream
from sextans.contracts import SSEEvent, SSEEventType


class FakeEventReader:
    def __init__(self, events: Callable[[str, str], SSEEvent]) -> None:
        self.events = events
        self.calls: list[tuple[UUID, str, int]] = []

    def read_after(self, session_id: UUID, after_id: str, block_ms: int):
        self.calls.append((session_id, after_id, block_ms))

        async def iterate():
            yield "11-0", self.events("e2", "继续输出")

        return iterate()


class ExplodingEventReader:
    def read_after(self, session_id: UUID, after_id: str, block_ms: int):
        raise AssertionError("event reader must not be called for an invalid cursor")


class HangingRedisClient:
    def __init__(self) -> None:
        self.closed = False

    async def xrevrange(self, key, count=1):
        return []

    async def xread(self, streams, block, count):
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


class OneEntryRedisClient:
    def __init__(self, events: Callable[[str, str], SSEEvent]) -> None:
        self.events = events
        self.closed = False

    async def xrevrange(self, key, count=1):
        return []

    async def xread(self, streams, block, count):
        return [
            (
                "session:events",
                [("11-0", {"event": self.events("e2", "x").model_dump_json()})],
            )
        ]

    async def aclose(self) -> None:
        self.closed = True


class BlockingEventReader:
    def __init__(self, events: Callable[[str, str], SSEEvent]) -> None:
        self.events = events
        self.closed = False

    def read_after(self, session_id: UUID, after_id: str, block_ms: int):
        closed = self

        async def iterate():
            try:
                yield "11-0", self.events("e2", "继续输出")
                await asyncio.Event().wait()
            finally:
                closed.closed = True

        return iterate()


class TestSseReplay:
    def create_user(self) -> UserRow:
        tenant = TenantRow.objects.using("default").create(
            name="demo", slug=f"demo-{uuid4().hex[:8]}"
        )
        return UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"user-{uuid4().hex[:8]}",
            role="member",
            email=f"{uuid4().hex[:6]}@example.com",
            password_hash=make_password("demo1234"),
        )

    def login_client(self, client: Client, user: UserRow) -> None:
        session = client.session
        session["user_id"] = str(user.id)
        session.save()

    def create_session_row(self, user: UserRow) -> Session:
        session = Session.create(
            tenant_id=user.tenant_id,
            user_id=user.id,
            title="会话",
            now=datetime.now(UTC),
        )
        DjangoSessionRepository().add(session)
        return session

    def make_event(self, event_id: str, delta: str) -> SSEEvent:
        return SSEEvent(
            id=event_id,
            type=SSEEventType.MESSAGE_DELTA,
            session_id="s1",
            data={"run_id": "run-1", "delta": delta},
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    async def test_redis_reader_replays_events_after_last_event_id(self) -> None:

        client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
        session_id = uuid4()
        key = SessionEventStream.key(session_id)
        try:
            await client.delete(key)
            first = await client.xadd(key, {"event": self.make_event("e1", "你").model_dump_json()})
            second = await client.xadd(
                key, {"event": self.make_event("e2", "好").model_dump_json()}
            )
            third = await client.xadd(key, {"event": self.make_event("e3", "！").model_dump_json()})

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

    async def test_redis_reader_tails_new_events_after_dollar_cursor(self) -> None:

        client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
        session_id = uuid4()
        key = SessionEventStream.key(session_id)
        try:
            await client.delete(key)
            reader = RedisEventStreamReader()
            stream = reader.read_after(session_id, "$", block_ms=50)
            assert await anext(stream) is None
            entry_id = await client.xadd(
                key, {"event": self.make_event("e1", "新输出").model_dump_json()}
            )
            got_id, event = await anext(stream)
            await stream.aclose()
            assert got_id == entry_id
            assert event.data["delta"] == "新输出"
        finally:
            await client.delete(key)
            await client.aclose()

    def read_stream(self, response) -> str:
        async def collect() -> str:
            chunks = [chunk async for chunk in response.streaming_content]
            return b"".join(
                chunk if isinstance(chunk, bytes) else chunk.encode() for chunk in chunks
            ).decode()

        return asyncio.run(collect())

    @pytest.mark.django_db(databases=["default", "session"])
    def test_sse_endpoint_replays_from_last_event_id_header(self) -> None:
        user = self.create_user()
        session = self.create_session_row(user)
        client = Client()
        self.login_client(client, user)
        reader = FakeEventReader(self.make_event)

        with patch("adapter.web.views.RedisEventStreamReader", return_value=reader):
            response = client.get(f"/api/sessions/{session.id}/events", HTTP_LAST_EVENT_ID="10-0")
            assert response.status_code == 200
            assert response["Content-Type"] == "text/event-stream"
            assert response["X-Accel-Buffering"] == "no"
            body = self.read_stream(response)

        assert reader.calls[0][0] == session.id
        assert reader.calls[0][1] == "10-0"
        assert body.startswith("id: 11-0\ndata: ")
        payload = json.loads(body.split("data: ", 1)[1].strip())
        assert payload["type"] == "message.delta"
        assert payload["data"]["delta"] == "继续输出"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_sse_endpoint_accepts_browser_event_stream_accept_header(self) -> None:
        user = self.create_user()
        session = self.create_session_row(user)
        client = Client()
        self.login_client(client, user)
        reader = FakeEventReader(self.make_event)

        with patch("adapter.web.views.RedisEventStreamReader", return_value=reader):
            response = client.get(
                f"/api/sessions/{session.id}/events",
                HTTP_ACCEPT="text/event-stream",
            )
            assert response.status_code == 200
            assert response["Content-Type"] == "text/event-stream"
            body = self.read_stream(response)

        assert "id: 11-0" in body

    @pytest.mark.django_db(databases=["default", "session"])
    def test_sse_endpoint_accepts_after_query_and_defaults_to_dollar(self) -> None:
        user = self.create_user()
        session = self.create_session_row(user)
        client = Client()
        self.login_client(client, user)

        reader = FakeEventReader(self.make_event)
        with patch("adapter.web.views.RedisEventStreamReader", return_value=reader):
            response = client.get(f"/api/sessions/{session.id}/events?after=9-0")
            _ = self.read_stream(response)
            assert reader.calls[0][1] == "9-0"
            response = client.get(f"/api/sessions/{session.id}/events")
            _ = self.read_stream(response)
            assert reader.calls[1][1] == "$"

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize(
        ("path_suffix", "headers"),
        [
            ("?after=not-a-cursor", {}),
            ("?after=10", {}),
            ("?after=10-0-0", {}),
            ("?after=10-", {}),
            ("", {"HTTP_LAST_EVENT_ID": "not-a-cursor"}),
            ("", {"HTTP_LAST_EVENT_ID": "1700000000000"}),
        ],
    )
    def test_sse_endpoint_rejects_invalid_cursor_with_400_envelope(
        self, path_suffix: str, headers: dict[str, str]
    ) -> None:
        user = self.create_user()
        session = self.create_session_row(user)
        client = Client()
        self.login_client(client, user)

        with patch("adapter.web.views.RedisEventStreamReader", return_value=ExplodingEventReader()):
            response = client.get(f"/api/sessions/{session.id}/events{path_suffix}", **headers)

        assert response.status_code == 400
        payload = response.json()
        assert payload["code"] == "INVALID_INPUT"
        assert "cursor" in payload["message"]
        assert payload["request_id"]

    async def test_redis_reader_rejects_invalid_cursor_without_connecting(self) -> None:

        def fail_from_url(*args, **kwargs):
            raise AssertionError("redis must not be contacted for an invalid cursor")

        reader = RedisEventStreamReader()
        with (
            patch("adapter.events.redis_stream.aioredis.from_url", side_effect=fail_from_url),
            pytest.raises(InvalidSessionInput),
        ):
            await anext(reader.read_after(uuid4(), "not-a-cursor", block_ms=50))

    async def test_redis_reader_closes_client_when_consumer_cancels(self) -> None:

        fake = HangingRedisClient()
        reader = RedisEventStreamReader()
        with patch("adapter.events.redis_stream.aioredis.from_url", return_value=fake):
            stream = reader.read_after(uuid4(), "0-0", block_ms=1000)
            pending = asyncio.create_task(anext(stream))
            await asyncio.sleep(0.05)
            assert fake.closed is False
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert fake.closed is True

    async def test_redis_reader_closes_client_when_stream_is_closed(self) -> None:

        fake = OneEntryRedisClient(self.make_event)
        reader = RedisEventStreamReader()
        with patch("adapter.events.redis_stream.aioredis.from_url", return_value=fake):
            stream = reader.read_after(uuid4(), "0-0", block_ms=1000)
            entry_id, _event = await anext(stream)
            assert entry_id == "11-0"
            assert fake.closed is False
            await stream.aclose()
        assert fake.closed is True

    @pytest.mark.django_db(databases=["default", "session"])
    def test_sse_endpoint_closes_reader_stream_when_client_disconnects(self) -> None:
        user = self.create_user()
        session = self.create_session_row(user)
        client = Client()
        self.login_client(client, user)
        reader = BlockingEventReader(self.make_event)

        with patch("adapter.web.views.RedisEventStreamReader", return_value=reader):
            response = client.get(f"/api/sessions/{session.id}/events")

        async def consume_then_disconnect() -> None:
            iterator = response.streaming_content.__aiter__()
            first = await iterator.__anext__()
            text = first.decode() if isinstance(first, bytes) else first
            assert "id: 11-0" in text
            pending = asyncio.create_task(iterator.__anext__())
            await asyncio.sleep(0.05)
            assert reader.closed is False
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending

        asyncio.run(consume_then_disconnect())
        assert reader.closed is True

    @pytest.mark.django_db(databases=["default", "session"])
    def test_sse_id_round_trips_as_resume_cursor_and_payload_keeps_domain_event_id(self) -> None:

        user = self.create_user()
        session = self.create_session_row(user)
        client = Client()
        self.login_client(client, user)
        key = SessionEventStream.key(session.id)

        async def seed() -> list[str]:
            redis_client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
            try:
                await redis_client.delete(key)
                ids = []
                for n in (1, 2, 3):
                    raw = self.make_event(f"e{n}", str(n)).model_dump_json()
                    ids.append(await redis_client.xadd(key, {"event": raw}))
                return ids
            finally:
                await redis_client.aclose()

        async def clean() -> None:
            redis_client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
            try:
                await redis_client.delete(key)
            finally:
                await redis_client.aclose()

        entry_ids = asyncio.run(seed())
        try:

            def read_frames(
                query: str, headers: dict[str, str], limit: int
            ) -> list[tuple[str, dict]]:
                response = client.get(f"/api/sessions/{session.id}/events{query}", **headers)
                assert response.status_code == 200

                async def collect() -> list[tuple[str, dict]]:
                    frames: list[tuple[str, dict]] = []
                    iterator = response.streaming_content.__aiter__()
                    try:
                        while len(frames) < limit:
                            chunk = await iterator.__anext__()
                            text = chunk.decode() if isinstance(chunk, bytes) else chunk
                            id_line, data_line = text.strip().split("\n", 1)
                            frames.append(
                                (
                                    id_line.removeprefix("id: "),
                                    json.loads(data_line.removeprefix("data: ")),
                                )
                            )
                    finally:
                        await iterator.aclose()
                    return frames

                return asyncio.run(collect())

            replayed = read_frames(f"?after={entry_ids[0]}", {}, limit=2)
            assert [frame_id for frame_id, _ in replayed] == [entry_ids[1], entry_ids[2]]
            assert [payload["id"] for _, payload in replayed] == ["e2", "e3"]
            assert all(payload["id"] not in entry_ids for _, payload in replayed)

            resumed = read_frames("", {"HTTP_LAST_EVENT_ID": replayed[0][0]}, limit=1)
            assert resumed == [replayed[1]]
            assert resumed[0][0] == entry_ids[2]
            assert resumed[0][1]["id"] == "e3"
        finally:
            asyncio.run(clean())
