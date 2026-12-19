from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from adapter.events.consumer import EventConsumer
from sextans_contracts import SSEEvent, SSEEventType

TENANT_ID = UUID("0190f000-0000-7000-8000-000000000001")
SESSION_ID = UUID("0190f000-0000-7000-8000-000000000002")
STREAM = f"session:{SESSION_ID}:events"


class FakeRedis:
    def __init__(self) -> None:
        self.unread: dict[str, list[tuple[str, dict]]] = {}
        self.pending: dict[str, list[tuple[str, dict]]] = {}
        self.acked: list[tuple[str, tuple[str, ...]]] = []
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
                self.pending.setdefault(key, []).extend(entries)
            else:
                entries = list(self.pending.get(key, []))
            if entries:
                response.append((key, entries))
        return response

    def xautoclaim(self, key, group, consumer, min_idle_time, start_id="0-0", count=None):
        return ("0-0", list(self.pending.get(key, [])), [])

    def xack(self, key: str, group: str, *ids: str) -> int:
        self.acked.append((key, ids))
        self.pending[key] = [(i, f) for i, f in self.pending.get(key, []) if i not in ids]
        return len(ids)


class FakeRecord:
    def __init__(self, fail_first: bool = False) -> None:
        self.calls: list[tuple[UUID, UUID, list[dict], str]] = []
        self.fail_first = fail_first
        self.failed = False

    def execute(self, tenant_id, session_id, content, event_id, status="completed", stream_id=None):
        if self.fail_first and not self.failed:
            self.failed = True
            raise RuntimeError("database unavailable")
        self.calls.append((tenant_id, session_id, content, event_id))


def make_event(event_id: str) -> SSEEvent:
    return SSEEvent(
        id=event_id,
        type=SSEEventType.MESSAGE_COMPLETED,
        session_id=str(SESSION_ID),
        data={
            "tenant_id": str(TENANT_ID),
            "content": [{"type": "text", "text": "回复"}],
        },
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def make_consumer(redis: FakeRedis, record: FakeRecord) -> EventConsumer:
    return EventConsumer(
        group="test-group",
        client=redis,
        record=record,
        claim_idle_ms=0,
    )


def test_failed_event_is_reclaimed_and_acked_on_retry() -> None:
    redis = FakeRedis()
    redis.add(STREAM, "1-0", {"event": make_event("evt-1").model_dump_json()})
    record = FakeRecord(fail_first=True)
    consumer = make_consumer(redis, record)

    assert consumer.poll_once(block_ms=0) == 0
    assert redis.acked == []
    assert record.calls == []

    assert consumer.poll_once(block_ms=0) == 1
    assert redis.acked == [(STREAM, ("1-0",))]
    assert record.calls == [
        (TENANT_ID, SESSION_ID, [{"type": "text", "text": "回复"}], "evt-1")
    ]


def test_successful_events_are_acked_in_one_batch() -> None:
    redis = FakeRedis()
    redis.add(STREAM, "1-0", {"event": make_event("evt-1").model_dump_json()})
    redis.add(STREAM, "2-0", {"event": make_event("evt-2").model_dump_json()})
    record = FakeRecord()
    consumer = make_consumer(redis, record)

    assert consumer.poll_once(block_ms=0) == 2
    assert redis.acked == [(STREAM, ("1-0", "2-0"))]
    assert [call[3] for call in record.calls] == ["evt-1", "evt-2"]


def test_consumer_discovers_stream_once_without_scanning_every_poll() -> None:
    redis = FakeRedis()
    redis.add(STREAM, "1-0", {"event": make_event("evt-1").model_dump_json()})
    record = FakeRecord()
    consumer = make_consumer(redis, record)

    assert consumer.poll_once(block_ms=0) == 1
    assert redis.group_calls == [STREAM]
    assert redis.scan_calls == 0

    assert consumer.poll_once(block_ms=0) == 0
    assert redis.group_calls == [STREAM]
    assert redis.scan_calls == 0


def test_consumer_discovers_new_session_stream_after_first_poll() -> None:
    redis = FakeRedis()
    record = FakeRecord()
    consumer = make_consumer(redis, record)
    assert consumer.poll_once(block_ms=0) == 0
    assert redis.group_calls == []

    new_stream = "session:0190f000-0000-7000-8000-000000000003:events"
    redis.add(new_stream, "1-0", {"event": make_event("evt-2").model_dump_json()})
    assert consumer.poll_once(block_ms=0) == 1
    assert redis.group_calls == [new_stream]
    assert [call[3] for call in record.calls] == ["evt-2"]


def test_consumer_recreates_group_for_stream_recreated_after_expiry() -> None:
    redis = FakeRedis()
    redis.add(STREAM, "1-0", {"event": make_event("evt-1").model_dump_json()})
    record = FakeRecord()
    consumer = make_consumer(redis, record)
    assert consumer.poll_once(block_ms=0) == 1

    # The stream and its registry entry expire, then the writer recreates both.
    redis.streams.discard(STREAM)
    redis.registry[STREAM] = 0.0
    assert consumer.poll_once(block_ms=0) == 0
    assert STREAM not in redis.registry

    redis.add(STREAM, "1-0", {"event": make_event("evt-2").model_dump_json()})
    assert consumer.poll_once(block_ms=0) == 1
    assert redis.group_calls == [STREAM, STREAM]
    assert [call[3] for call in record.calls] == ["evt-1", "evt-2"]
