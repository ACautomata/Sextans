from __future__ import annotations

import os
import time
from uuid import uuid4

import redis.asyncio as aioredis
from runtime_app.config import Settings
from runtime_app.events import RedisEventWriter
from sextans_common import SessionEventStream
from sextans_contracts import SSEEvent, SSEEventType

REDIS_URL = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0")


async def test_redis_event_writer_bounds_stream_length_and_sets_ttl() -> None:
    client = aioredis.from_url(REDIS_URL, decode_responses=True)
    writer = RedisEventWriter(REDIS_URL, maxlen=5, ttl_seconds=60)
    session_id = uuid4()
    key = SessionEventStream.key(session_id)
    registry = SessionEventStream.registry_key()
    try:
        await client.delete(key)
        await client.zrem(registry, key)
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
    finally:
        await client.delete(key)
        await client.zrem(registry, key)
        await writer.close()
        await client.aclose()


async def test_redis_event_writer_keeps_completed_event_within_retention_window() -> None:
    client = aioredis.from_url(REDIS_URL, decode_responses=True)
    writer = RedisEventWriter(REDIS_URL, maxlen=5, ttl_seconds=60)
    session_id = uuid4()
    key = SessionEventStream.key(session_id)
    registry = SessionEventStream.registry_key()
    try:
        await client.delete(key)
        await client.zrem(registry, key)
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
        await client.delete(key)
        await client.zrem(registry, key)
        await writer.close()
        await client.aclose()


def test_settings_reads_event_stream_limits() -> None:
    settings = Settings.from_env(
        {
            "ALLOW_DEV_DEFAULTS": "true",
            "EVENT_STREAM_MAXLEN": "50",
            "EVENT_STREAM_TTL_SECONDS": "120",
        }
    )
    assert settings.event_stream_maxlen == 50
    assert settings.event_stream_ttl_seconds == 120


def test_settings_default_event_stream_limits() -> None:
    settings = Settings.from_env({"ALLOW_DEV_DEFAULTS": "true"})
    assert settings.event_stream_maxlen == 1000
    assert settings.event_stream_ttl_seconds == 3600
