from __future__ import annotations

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
    def __init__(self, redis_url: str) -> None:
        self._client = aioredis.from_url(redis_url, decode_responses=True)

    async def emit(self, session_id: UUID, event_type: SSEEventType, data: dict[str, Any]) -> str:
        event = SSEEvent(
            id=str(Uuid7.new()),
            type=event_type,
            session_id=str(session_id),
            data=data,
            created_at=datetime.now(UTC),
        )
        entry_id = await self._client.xadd(
            SessionEventStream.key(session_id), {"event": event.model_dump_json()}
        )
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
