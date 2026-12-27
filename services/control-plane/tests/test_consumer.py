from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import redis as redis_library
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import Message as MessageRow
from adapter.events.consumer import EventConsumer, EventStreamRegistry
from application.session.model import InvalidSessionInput, Session, SessionNotWritable
from application.session.use_case import RecordAssistantMessage
from django.conf import settings
from django.db import connections
from runtime.app.events import RedisEventWriter
from sextans.common import SessionEventStream
from sextans.contracts import SSEEvent, SSEEventType

TENANT_ID = UUID("0190f000-0000-7000-8000-000000000001")
SESSION_ID = UUID("0190f000-0000-7000-8000-000000000002")
STREAM = SessionEventStream.durable_key(SESSION_ID)
DEAD_LETTER_STREAM = "events:dead-letter"


class FakeRedis:
    def __init__(self) -> None:
        self.unread: dict[str, list[tuple[str, dict]]] = {}
        self.pending: dict[str, list[tuple[str, dict]]] = {}
        self.deliveries: dict[tuple[str, str], int] = {}
        self.acked: list[tuple[str, tuple[str, ...]]] = []
        self.dead_letters: list[tuple[str, dict]] = []
        self.streams: set[str] = set()
        self.registry: dict[str, float] = {}
        self.scan_calls = 0
        self.group_calls: list[str] = []

    def add(self, key: str, entry_id: str, fields: dict) -> None:
        self.unread.setdefault(key, []).append((entry_id, fields))
        self.streams.add(key)
        self.registry[key] = float("inf")

    def scan_iter(self, match: str | None = None):
        self.scan_calls += 1
        return list(self.unread.keys() | self.pending.keys())

    def zadd(self, name: str, mapping: dict[str, float]) -> int:
        self.registry.update(mapping)
        return len(mapping)

    def zremrangebyscore(self, name: str, min: float | str, max: float | str) -> int:
        removed = [k for k, score in self.registry.items() if score <= float(max)]
        for key in removed:
            del self.registry[key]
        return len(removed)

    def zrangebyscore(self, name: str, min: float | str, max: float | str) -> list[str]:
        return [key for key, score in self.registry.items() if score > float(min)]

    def zrem(self, name: str, *members: str) -> int:
        removed = 0
        for member in members:
            if member in self.registry:
                del self.registry[member]
                removed += 1
        return removed

    def exists(self, key: str) -> int:
        return int(key in self.streams)

    def xgroup_create(self, key: str, group: str, id: str = "0", mkstream: bool = False):
        self.group_calls.append(key)
        return True

    def xreadgroup(self, group, consumer, streams, count=None, block=None):
        response = []
        for key, cursor in streams.items():
            if cursor == ">":
                entries = self.unread.pop(key, [])
                for entry_id, _fields in entries:
                    self.deliveries[(key, entry_id)] = (
                        self.deliveries.get((key, entry_id), 0) + 1
                    )
                self.pending.setdefault(key, []).extend(entries)
            else:
                entries = list(self.pending.get(key, []))
            if entries:
                response.append((key, entries))
        return response

    def xautoclaim(self, key, group, consumer, min_idle_time, start_id="0-0", count=None):
        entries = list(self.pending.get(key, []))
        for entry_id, _fields in entries:
            self.deliveries[(key, entry_id)] = self.deliveries.get((key, entry_id), 0) + 1
        return ("0-0", entries, [])

    def xpending_range(self, key, group, min, max, count, consumername=None):
        return [
            {
                "message_id": entry_id,
                "consumer": "consumer",
                "time_since_delivered": 0,
                "times_delivered": self.deliveries.get((key, entry_id), 0),
            }
            for entry_id, _fields in self.pending.get(key, [])
            if min <= entry_id <= max
        ][:count]

    def xadd(self, key: str, fields: dict) -> str:
        self.dead_letters.append((key, fields))
        return f"{len(self.dead_letters)}-0"

    def xack(self, key: str, group: str, *ids: str) -> int:
        self.acked.append((key, ids))
        self.pending[key] = [(i, f) for i, f in self.pending.get(key, []) if i not in ids]
        return len(ids)


class FakeRecord:
    def __init__(
        self,
        fail_first: bool = False,
        fail_always: bool = False,
        error: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[UUID, UUID, list[dict], str]] = []
        self.stream_ids: list[str | None] = []
        self.fail_first = fail_first
        self.fail_always = fail_always
        self.error = error
        self.failed = False

    def execute(self, tenant_id, session_id, content, event_id, status="completed", stream_id=None):
        if self.fail_always or (self.fail_first and not self.failed):
            self.failed = True
            raise self.error or RuntimeError("database unavailable")
        self.calls.append((tenant_id, session_id, content, event_id))
        self.stream_ids.append(stream_id)


























class StopLoop(BaseException):
    pass


class TestConsumer:
    def make_event(self, event_id: str, data: dict | None = None) -> SSEEvent:
        return SSEEvent(
            id=event_id,
            type=SSEEventType.MESSAGE_COMPLETED,
            session_id=str(SESSION_ID),
            data=data
            if data is not None
            else {
                "tenant_id": str(TENANT_ID),
                "content": [{"type": "text", "text": "回复"}],
            },
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    def make_consumer(self,
        redis: FakeRedis,
        record: FakeRecord,
        max_deliveries: int | None = None,
    ) -> EventConsumer:
        return EventConsumer(
            group="test-group",
            client=redis,
            record=record,
            claim_idle_ms=0,
            max_deliveries=max_deliveries,
        )

    def test_failed_event_is_reclaimed_and_acked_on_retry(self) -> None:
        redis = FakeRedis()
        redis.add(STREAM, "1-0", {"event": self.make_event("evt-1").model_dump_json()})
        record = FakeRecord(fail_first=True)
        consumer = self.make_consumer(redis, record)

        assert consumer.poll_once(block_ms=0) == 0
        assert redis.acked == []
        assert record.calls == []
        assert redis.dead_letters == []

        assert consumer.poll_once(block_ms=0) == 1
        assert redis.acked == [(STREAM, ("1-0",))]
        assert record.calls == [
            (TENANT_ID, SESSION_ID, [{"type": "text", "text": "回复"}], "evt-1")
        ]

    def test_successful_events_are_acked_in_one_batch(self) -> None:
        redis = FakeRedis()
        redis.add(STREAM, "1-0", {"event": self.make_event("evt-1").model_dump_json()})
        redis.add(STREAM, "2-0", {"event": self.make_event("evt-2").model_dump_json()})
        record = FakeRecord()
        consumer = self.make_consumer(redis, record)

        assert consumer.poll_once(block_ms=0) == 2
        assert redis.acked == [(STREAM, ("1-0", "2-0"))]
        assert [call[3] for call in record.calls] == ["evt-1", "evt-2"]

    @pytest.mark.parametrize(
        ("error", "expected_type"),
        [
            (SessionNotWritable("session status is archived"), "SessionNotWritable"),
            (InvalidSessionInput("content cannot be empty"), "InvalidSessionInput"),
            (KeyError("tenant_id"), "KeyError"),
        ],
    )
    def test_permanent_failure_is_dead_lettered_and_acked(self,
        error: Exception, expected_type: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        redis = FakeRedis()
        raw = self.make_event("evt-bad").model_dump_json()
        redis.add(STREAM, "1-0", {"event": raw})
        record = FakeRecord(fail_first=True, error=error)
        consumer = self.make_consumer(redis, record)

        with caplog.at_level(logging.WARNING, logger="adapter.events.consumer"):
            assert consumer.poll_once(block_ms=0) == 1

        assert redis.acked == [(STREAM, ("1-0",))]
        assert redis.pending == {STREAM: []}
        assert len(redis.dead_letters) == 1
        stream, fields = redis.dead_letters[0]
        assert stream == DEAD_LETTER_STREAM
        assert fields["event_id"] == "evt-bad"
        assert fields["stream"] == STREAM
        assert fields["entry_id"] == "1-0"
        assert fields["error_type"] == expected_type
        assert fields["error_message"] == str(error)
        assert fields["payload"] == raw
        assert any(record.levelno == logging.WARNING for record in caplog.records)

        # The dead-lettered entry is not retried on later polls.
        assert consumer.poll_once(block_ms=0) == 0
        assert len(record.calls) == 0
        assert len(redis.dead_letters) == 1

    def test_malformed_event_payload_is_dead_lettered_and_acked(self) -> None:
        redis = FakeRedis()
        redis.add(STREAM, "1-0", {"event": "{not json"})
        record = FakeRecord()
        consumer = self.make_consumer(redis, record)

        assert consumer.poll_once(block_ms=0) == 1

        assert redis.acked == [(STREAM, ("1-0",))]
        stream, fields = redis.dead_letters[0]
        assert stream == DEAD_LETTER_STREAM
        assert fields["stream"] == STREAM
        assert fields["entry_id"] == "1-0"
        assert fields["payload"] == "{not json"
        assert fields["error_type"] == "ValidationError"

    def test_event_exceeding_max_deliveries_is_dead_lettered_and_acked(self) -> None:
        redis = FakeRedis()
        redis.add(STREAM, "1-0", {"event": self.make_event("evt-flaky").model_dump_json()})
        record = FakeRecord(fail_always=True)
        consumer = self.make_consumer(redis, record, max_deliveries=2)

        assert consumer.poll_once(block_ms=0) == 0
        assert redis.dead_letters == []
        assert redis.acked == []

        assert consumer.poll_once(block_ms=0) == 1
        assert redis.acked == [(STREAM, ("1-0",))]
        stream, fields = redis.dead_letters[0]
        assert stream == DEAD_LETTER_STREAM
        assert fields["event_id"] == "evt-flaky"
        assert fields["entry_id"] == "1-0"
        assert fields["error_type"] == "RuntimeError"
        assert fields["payload"] == self.make_event("evt-flaky").model_dump_json()

        assert consumer.poll_once(block_ms=0) == 0
        assert len(redis.dead_letters) == 1

    def test_consumer_discovers_stream_once_without_scanning_every_poll(self) -> None:
        redis = FakeRedis()
        redis.add(STREAM, "1-0", {"event": self.make_event("evt-1").model_dump_json()})
        record = FakeRecord()
        consumer = self.make_consumer(redis, record)

        assert consumer.poll_once(block_ms=0) == 1
        assert redis.group_calls == [STREAM]
        assert redis.scan_calls == 0

        assert consumer.poll_once(block_ms=0) == 0
        assert redis.group_calls == [STREAM]
        assert redis.scan_calls == 0

    def test_consumer_discovers_new_session_stream_after_first_poll(self) -> None:
        redis = FakeRedis()
        record = FakeRecord()
        consumer = self.make_consumer(redis, record)
        assert consumer.poll_once(block_ms=0) == 0
        assert redis.group_calls == []

        new_stream = SessionEventStream.durable_key("0190f000-0000-7000-8000-000000000003")
        redis.add(new_stream, "1-0", {"event": self.make_event("evt-2").model_dump_json()})
        assert consumer.poll_once(block_ms=0) == 1
        assert redis.group_calls == [new_stream]
        assert [call[3] for call in record.calls] == ["evt-2"]

    def test_consumer_recreates_group_for_stream_recreated_after_expiry(self) -> None:
        redis = FakeRedis()
        redis.add(STREAM, "1-0", {"event": self.make_event("evt-1").model_dump_json()})
        record = FakeRecord()
        consumer = self.make_consumer(redis, record)
        assert consumer.poll_once(block_ms=0) == 1

        # The stream and its registry entry expire, then the writer recreates both.
        redis.streams.discard(STREAM)
        redis.registry[STREAM] = 0.0
        assert consumer.poll_once(block_ms=0) == 0
        assert STREAM not in redis.registry

        redis.add(STREAM, "1-0", {"event": self.make_event("evt-2").model_dump_json()})
        assert consumer.poll_once(block_ms=0) == 1
        assert redis.group_calls == [STREAM, STREAM]
        assert [call[3] for call in record.calls] == ["evt-1", "evt-2"]

    async def test_consumer_persists_event_from_durable_stream_after_replay_trimmed(self,
        redis_client,
    ) -> None:
        session_id = uuid4()
        replay_key = SessionEventStream.key(session_id)
        durable_key = SessionEventStream.durable_key(session_id)
        replay_registry = SessionEventStream.registry_key()
        durable_registry = SessionEventStream.durable_registry_key()
        writer = RedisEventWriter(settings.REDIS_URL, maxlen=4, ttl_seconds=60)
        try:
            redis_client.delete(replay_key, durable_key)
            redis_client.zrem(replay_registry, replay_key)
            redis_client.zrem(durable_registry, durable_key)
            for index in range(3):
                await writer.emit(
                    session_id,
                    SSEEventType.MESSAGE_DELTA,
                    {"run_id": "run-1", "delta": str(index)},
                )
            replay_id = await writer.emit(
                session_id,
                SSEEventType.MESSAGE_COMPLETED,
                {"tenant_id": str(TENANT_ID), "content": [{"type": "text", "text": "回复"}]},
            )
            for index in range(3, 10):
                await writer.emit(
                    session_id,
                    SSEEventType.MESSAGE_DELTA,
                    {"run_id": "run-1", "delta": str(index)},
                )

            assert redis_client.xlen(replay_key) <= 4
            replay_types = [
                SSEEvent.model_validate_json(fields["event"]).type
                for _entry_id, fields in redis_client.xrange(replay_key)
            ]
            assert SSEEventType.MESSAGE_COMPLETED not in replay_types

            durable_entry_id, durable_fields = redis_client.xrange(durable_key)[0]
            persisted = SSEEvent.model_validate_json(durable_fields["event"])
            assert persisted.type == SSEEventType.MESSAGE_COMPLETED
            for key in list(redis_client.zrangebyscore(durable_registry, "-inf", "+inf")):
                if key != durable_key:
                    redis_client.zrem(durable_registry, key)
            record = FakeRecord()
            consumer = EventConsumer(
                group=f"test-group-{uuid4().hex[:8]}",
                client=redis_client,
                record=record,
                claim_idle_ms=0,
            )
            assert consumer.poll_once(block_ms=0) >= 1

            assert record.calls == [
                (
                    TENANT_ID,
                    session_id,
                    [{"type": "text", "text": "回复"}],
                    persisted.id,
                )
            ]
            assert record.stream_ids == [replay_id]
            assert redis_client.xlen(durable_key) == 1
            assert durable_entry_id
        finally:
            redis_client.delete(replay_key, durable_key)
            redis_client.zrem(replay_registry, replay_key)
            redis_client.zrem(durable_registry, durable_key)
            await writer.close()

    def test_disappearing_stream_is_rediscovered_without_crashing_the_consumer(self) -> None:

        redis = FakeRedis()
        redis.streams.add(STREAM)
        redis.registry[STREAM] = float("inf")

        def disappear(*args, **kwargs):
            redis.streams.clear()
            redis.registry.clear()
            raise redis_library.ResponseError("NOGROUP No such key or consumer group")

        redis.xautoclaim = disappear
        consumer = self.make_consumer(redis, FakeRecord())
        assert consumer.poll_once(block_ms=0) == 0
        assert consumer.poll_once(block_ms=0) == 0

    @pytest.mark.django_db(transaction=True, databases=["default", "session"])
    def test_consumer_loop_recovers_after_database_connection_is_closed(self, monkeypatch) -> None:
        tenant = TenantRow.objects.create(name="恢复测试租户", slug=f"recovery-{uuid4().hex}")
        user = UserRow.objects.create(
            tenant=tenant, username=f"recovery-{uuid4().hex}", role="member"
        )
        session = Session.create(
            tenant_id=tenant.id, user_id=user.id, title="连接恢复", now=datetime.now(UTC)
        )
        DjangoSessionRepository().add(session)
        stream = SessionEventStream.durable_key(session.id)
        redis = FakeRedis()
        event = self.make_event(
            "evt-recovered",
            {"tenant_id": str(tenant.id), "content": [{"type": "text", "text": "恢复结果"}]},
        )
        event.session_id = str(session.id)
        redis.add(stream, "1-0", {"event": event.model_dump_json()})
        consumer = EventConsumer(
            group=f"recovery-{uuid4().hex}",
            client=redis,
            record=RecordAssistantMessage(DjangoSessionRepository()),
            claim_idle_ms=0,
        )
        connection = connections["session"]
        connection.ensure_connection()
        connection.connection.close()
        connection.close_at = 0
        calls = 0
        original_poll = consumer.poll_once

        def poll_twice(**kwargs):
            nonlocal calls
            calls += 1
            result = original_poll(**kwargs)
            if calls == 2:
                raise StopLoop
            return result

        monkeypatch.setattr(consumer, "poll_once", poll_twice)
        with pytest.raises(StopLoop):
            consumer.run_forever()

        assert calls == 2
        assert MessageRow.objects.filter(event_id="evt-recovered").count() == 1
        assert redis.acked == [(stream, ("1-0",))]

    def test_verification_registry_does_not_consume_business_streams(self) -> None:
        redis = FakeRedis()
        redis.add(STREAM, "1-0", {"event": self.make_event("business-event").model_dump_json()})
        verification_stream = "recovery-verification:test"
        redis.unread[verification_stream] = [
            ("1-0", {"event": self.make_event("verification-event").model_dump_json()})
        ]
        redis.streams.add(verification_stream)
        verification_registry = "recovery-verification:registry:test"
        registries = {
            SessionEventStream.durable_registry_key(): {STREAM: float("inf")},
            verification_registry: {verification_stream: float("inf")},
        }
        redis.registry = registries[SessionEventStream.durable_registry_key()]
        redis.zremrangebyscore = lambda name, min, max: 0
        redis.zrangebyscore = lambda name, min, max: sorted(registries[name])
        consumer = self.make_consumer(redis, FakeRecord())
        consumer._streams = EventStreamRegistry(redis, "test-group", verification_registry)
        assert consumer.poll_once(block_ms=0) == 1
        assert redis.acked == [(verification_stream, ("1-0",))]
        assert len(redis.unread[STREAM]) == 1
