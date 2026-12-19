from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

import redis.asyncio as aioredis
from sextans_common import SessionEventStream, Uuid7
from sextans_contracts import SSEEvent, SSEEventType


class EventWriter(Protocol):
    async def emit(
        self, session_id: UUID, event_type: SSEEventType, data: dict[str, Any]
    ) -> str: ...


class RedisEventWriter:
    """Writes session events to a bounded, expiring Redis Stream.

    Each stream keeps at most ``maxlen`` entries and expires after ``ttl_seconds``
    without writes. The stream key is also registered in the session stream registry
    (scored by its expiry time) so consumers discover new streams without scanning.
    """

    def __init__(self, redis_url: str, maxlen: int = 1000, ttl_seconds: int = 3600) -> None:
        self._client = aioredis.from_url(redis_url, decode_responses=True)
        self._maxlen = maxlen
        self._ttl_seconds = ttl_seconds

    async def emit(self, session_id: UUID, event_type: SSEEventType, data: dict[str, Any]) -> str:
        event = SSEEvent(
            id=str(Uuid7.new()),
            type=event_type,
            session_id=str(session_id),
            data=data,
            created_at=datetime.now(UTC),
        )
        key = SessionEventStream.key(session_id)
        async with self._client.pipeline(transaction=False) as pipe:
            pipe.xadd(
                key,
                {"event": event.model_dump_json()},
                maxlen=self._maxlen,
                approximate=False,
            )
            pipe.expire(key, self._ttl_seconds)
            pipe.zadd(
                SessionEventStream.registry_key(),
                {key: time.time() + self._ttl_seconds},
            )
            entry_id, _, _ = await pipe.execute()
        return str(entry_id)

    async def ping(self) -> bool:
        return bool(await self._client.ping())

    async def stream_length(self, key: str) -> int:
        return int(await self._client.xlen(key))

    async def close(self) -> None:
        await self._client.aclose()


class NullEventWriter:
    """Event sink used when a graph runs without an event stream (e.g. unit tests)."""

    async def emit(self, session_id: UUID, event_type: SSEEventType, data: dict[str, Any]) -> str:
        return ""
