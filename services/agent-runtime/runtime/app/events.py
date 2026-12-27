from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

import redis.asyncio as aioredis
from sextans.common import SessionEventStream, Uuid7
from sextans.contracts import ActorKind, SSEEvent, SSEEventType


class EventWriter(Protocol):
    async def emit(
        self, session_id: UUID, event_type: SSEEventType, data: dict[str, Any]
    ) -> str: ...


class EventActorEnvelopeBuilder:
    """Builds the canonical actor fields carried by every runtime event."""

    def apply(
        self,
        data: dict[str, Any],
        *,
        kind: str = "main_assistant",
        actor_id: str = "main",
    ) -> dict[str, Any]:
        payload = dict(data)
        payload["actor_kind"] = kind
        payload["actor_id"] = actor_id
        payload["actor"] = {"kind": kind, "id": actor_id}
        if ActorKind.is_teammate(kind):
            payload["teammate_id"] = (
                ActorKind.teammate_id_from_actor_id(str(actor_id))
                or str(actor_id).removeprefix("teammate:")
            )
        else:
            payload.pop("teammate_id", None)
        return payload

    def from_identity(
        self, data: dict[str, Any], actor: dict[str, Any] | None
    ) -> dict[str, Any]:
        identity = actor or {}
        return self.apply(
            data,
            kind=str(identity.get("actor_kind", "main_assistant")),
            actor_id=str(identity.get("actor_id", "main")),
        )

    def from_state(self, state: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        return self.apply(
            data,
            kind=str(state.get("actor_kind") or "main_assistant"),
            actor_id=str(state.get("actor_id") or "main"),
        )


EventActorEnvelope = EventActorEnvelopeBuilder()


class RedisEventWriter:
    """Writes session events to bounded replay streams and durable persistence streams.

    Every event goes to the per-session replay stream, which keeps at most ``maxlen``
    entries and expires after ``ttl_seconds`` without writes, and is registered in the
    replay stream registry for SSE readers. Events the control-plane must persist
    (everything except incremental ``message.delta`` and replay-only ``run.completed``)
    are also written to a per-session durable stream without a MAXLEN cap and
    registered in the durable stream registry for the event consumer. The durable
    stream expires after the same idle TTL so both streams share one retention window.
    Each durable entry records the replay entry id in ``replay_id`` so the consumer's
    ``last_event_id`` cursor stays valid for SSE replay.
    """

    PERSISTED_EVENT_TYPES = frozenset(
        {
            SSEEventType.MESSAGE_COMPLETED,
            SSEEventType.SESSION_STATUS,
            SSEEventType.ERROR,
            SSEEventType.REVIEW_DECIDED,
            SSEEventType.TOOL_CALL_STARTED,
            SSEEventType.TOOL_CALL_COMPLETED,
            SSEEventType.INTERRUPT_REQUESTED,
            SSEEventType.INTERRUPT_RESOLVED,
            SSEEventType.ARTIFACT_CREATED,
            SSEEventType.SKILL_ACTIVATED,
            SSEEventType.SKILL_DEACTIVATED,
            SSEEventType.MEMORY_HOT_NOTE_UPDATED,
            SSEEventType.OPERATION_STARTED,
            SSEEventType.OPERATION_WAITING,
            SSEEventType.OPERATION_COMPLETED,
            SSEEventType.RUN_COMPLETED,
            SSEEventType.MEMORY_INDEX_CREATED,
            SSEEventType.MEMORY_INDEX_REVISED,
            SSEEventType.MEMORY_INDEX_SUGGESTED,
            SSEEventType.MEMORY_INDEX_DECIDED,
            SSEEventType.MCP_DECLARATION,
            SSEEventType.INTERFACE_GENERATED,
        }
    )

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
        payload = event.model_dump_json()
        replay_key = SessionEventStream.key(session_id)
        expires_at = time.time() + self._ttl_seconds
        if event_type not in self.PERSISTED_EVENT_TYPES:
            async with self._client.pipeline(transaction=False) as pipe:
                pipe.xadd(
                    replay_key,
                    {"event": payload},
                    maxlen=self._maxlen,
                    approximate=False,
                )
                pipe.expire(replay_key, self._ttl_seconds)
                pipe.zadd(SessionEventStream.registry_key(), {replay_key: expires_at})
                entry_id, _, _ = await pipe.execute()
            return str(entry_id)
        replay_id = await self._client.xadd(
            replay_key,
            {"event": payload},
            maxlen=self._maxlen,
            approximate=False,
        )
        durable_key = SessionEventStream.durable_key(session_id)
        async with self._client.pipeline(transaction=False) as pipe:
            pipe.expire(replay_key, self._ttl_seconds)
            pipe.zadd(SessionEventStream.registry_key(), {replay_key: expires_at})
            pipe.xadd(
                durable_key,
                {"event": payload, "replay_id": str(replay_id)},
            )
            pipe.expire(durable_key, self._ttl_seconds)
            pipe.zadd(SessionEventStream.durable_registry_key(), {durable_key: expires_at})
            await pipe.execute()
        return str(replay_id)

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
