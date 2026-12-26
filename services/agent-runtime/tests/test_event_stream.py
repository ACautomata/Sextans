from __future__ import annotations

import os
import time
from uuid import uuid4

import redis.asyncio as aioredis
from runtime.app.config import Settings
from runtime.app.events import RedisEventWriter
from sextans.common import SessionEventStream
from sextans.contracts import SSEEvent, SSEEventType

REDIS_URL = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0")


class TestEventStream:
    async def test_redis_event_writer_bounds_stream_length_and_sets_ttl(self) -> None:
        client = aioredis.from_url(REDIS_URL, decode_responses=True)
        writer = RedisEventWriter(REDIS_URL, maxlen=5, ttl_seconds=60)
        session_id = uuid4()
        key = SessionEventStream.key(session_id)
        registry = SessionEventStream.registry_key()
        durable_key = SessionEventStream.durable_key(session_id)
        durable_registry = SessionEventStream.durable_registry_key()
        try:
            await client.delete(key, durable_key)
            await client.zrem(registry, key)
            await client.zrem(durable_registry, durable_key)
            for index in range(12):
                await writer.emit(
                    session_id,
                    SSEEventType.MESSAGE_DELTA,
                    {"run_id": "run-1", "delta": str(index)},
                )

            assert await client.xlen(key) <= 5
            ttl = await client.ttl(key)
            assert 0 < ttl <= 60
            score = await client.zscore(registry, key)
            assert score is not None
            assert score > time.time()
            assert await client.xlen(durable_key) == 0
            assert await client.zscore(durable_registry, durable_key) is None
        finally:
            await client.delete(key, durable_key)
            await client.zrem(registry, key)
            await client.zrem(durable_registry, durable_key)
            await writer.close()
            await client.aclose()


    async def test_redis_event_writer_keeps_completed_event_within_retention_window(self) -> None:
        client = aioredis.from_url(REDIS_URL, decode_responses=True)
        writer = RedisEventWriter(REDIS_URL, maxlen=5, ttl_seconds=60)
        session_id = uuid4()
        key = SessionEventStream.key(session_id)
        registry = SessionEventStream.registry_key()
        durable_key = SessionEventStream.durable_key(session_id)
        durable_registry = SessionEventStream.durable_registry_key()
        try:
            await client.delete(key, durable_key)
            await client.zrem(registry, key)
            await client.zrem(durable_registry, durable_key)
            for index in range(8):
                await writer.emit(
                    session_id,
                    SSEEventType.MESSAGE_DELTA,
                    {"run_id": "run-1", "delta": str(index)},
                )
            await writer.emit(
                session_id,
                SSEEventType.MESSAGE_COMPLETED,
                {"tenant_id": str(uuid4()), "content": [{"type": "text", "text": "回复"}]},
            )

            assert await client.xlen(key) <= 5
            entries = await client.xrevrange(key, count=1)
            assert entries
            event = SSEEvent.model_validate_json(entries[0][1]["event"])
            assert event.type == SSEEventType.MESSAGE_COMPLETED
        finally:
            await client.delete(key, durable_key)
            await client.zrem(registry, key)
            await client.zrem(durable_registry, durable_key)
            await writer.close()
            await client.aclose()


    async def test_persisted_events_survive_replay_stream_trimming(self) -> None:
        client = aioredis.from_url(REDIS_URL, decode_responses=True)
        writer = RedisEventWriter(REDIS_URL, maxlen=5, ttl_seconds=60)
        session_id = uuid4()
        key = SessionEventStream.key(session_id)
        registry = SessionEventStream.registry_key()
        durable_key = SessionEventStream.durable_key(session_id)
        durable_registry = SessionEventStream.durable_registry_key()
        tenant_id = uuid4()
        try:
            await client.delete(key, durable_key)
            await client.zrem(registry, key)
            await client.zrem(durable_registry, durable_key)
            for index in range(12):
                await writer.emit(
                    session_id,
                    SSEEventType.MESSAGE_DELTA,
                    {"run_id": "run-1", "delta": str(index)},
                )
            completed_id = await writer.emit(
                session_id,
                SSEEventType.MESSAGE_COMPLETED,
                {"tenant_id": str(tenant_id), "content": [{"type": "text", "text": "回复"}]},
            )
            for index in range(12, 30):
                await writer.emit(
                    session_id,
                    SSEEventType.MESSAGE_DELTA,
                    {"run_id": "run-1", "delta": str(index)},
                )
            await writer.emit(
                session_id,
                SSEEventType.ARTIFACT_CREATED,
                {"tenant_id": str(tenant_id), "artifact_id": str(uuid4())},
            )
            for index in range(30, 40):
                await writer.emit(
                    session_id,
                    SSEEventType.MESSAGE_DELTA,
                    {"run_id": "run-1", "delta": str(index)},
                )

            # The bounded replay stream has trimmed the earlier persisted events away.
            assert await client.xlen(key) <= 5
            replay_types = [
                SSEEvent.model_validate_json(fields["event"]).type
                for _entry_id, fields in await client.xrange(key)
            ]
            assert SSEEventType.MESSAGE_COMPLETED not in replay_types
            assert SSEEventType.ARTIFACT_CREATED not in replay_types

            # The durable stream keeps both persisted events in full, untrimmed.
            durable_entries = await client.xrange(durable_key)
            assert len(durable_entries) == 2
            durable_events = [
                SSEEvent.model_validate_json(fields["event"]) for _id, fields in durable_entries
            ]
            assert [event.type for event in durable_events] == [
                SSEEventType.MESSAGE_COMPLETED,
                SSEEventType.ARTIFACT_CREATED,
            ]
            assert durable_entries[0][1]["replay_id"] == completed_id
            assert await client.ttl(durable_key) > 0
            score = await client.zscore(durable_registry, durable_key)
            assert score is not None
            assert score > time.time()
        finally:
            await client.delete(key, durable_key)
            await client.zrem(registry, key)
            await client.zrem(durable_registry, durable_key)
            await writer.close()
            await client.aclose()


    def test_settings_reads_event_stream_limits(self) -> None:
        settings = Settings.from_env(
            {
                "ALLOW_DEV_DEFAULTS": "true",
                "EVENT_STREAM_MAXLEN": "50",
                "EVENT_STREAM_TTL_SECONDS": "120",
            }
        )
        assert settings.event_stream_maxlen == 50
        assert settings.event_stream_ttl_seconds == 120


    def test_settings_default_event_stream_limits(self) -> None:
        settings = Settings.from_env({"ALLOW_DEV_DEFAULTS": "true"})
        assert settings.event_stream_maxlen == 1000
        assert settings.event_stream_ttl_seconds == 3600


    async def test_declarations_use_existing_durable_consumer_stream(self) -> None:
        client = aioredis.from_url(REDIS_URL, decode_responses=True)
        writer = RedisEventWriter(REDIS_URL, ttl_seconds=60)
        session_id = uuid4()
        key = SessionEventStream.key(session_id)
        durable_key = SessionEventStream.durable_key(session_id)
        registry = SessionEventStream.durable_registry_key()
        try:
            await client.delete(key, durable_key)
            await client.zrem(registry, durable_key)

            for event_type in (
                SSEEventType.MEMORY_INDEX_CREATED,
                SSEEventType.MEMORY_INDEX_REVISED,
                SSEEventType.MEMORY_INDEX_SUGGESTED,
                SSEEventType.MEMORY_INDEX_DECIDED,
                SSEEventType.MCP_DECLARATION,
            ):
                await writer.emit(session_id, event_type, {"state": "pending"})

            entries = await client.xrange(durable_key)
            assert len(entries) == 5
            assert [
                SSEEvent.model_validate_json(fields["event"]).type
                for _entry_id, fields in entries
            ] == [
                SSEEventType.MEMORY_INDEX_CREATED,
                SSEEventType.MEMORY_INDEX_REVISED,
                SSEEventType.MEMORY_INDEX_SUGGESTED,
                SSEEventType.MEMORY_INDEX_DECIDED,
                SSEEventType.MCP_DECLARATION,
            ]
            assert all(fields["replay_id"] for _entry_id, fields in entries)
        finally:
            await client.delete(key, durable_key)
            await client.zrem(registry, durable_key)
            await writer.close()
            await client.aclose()
