from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import redis
from django.conf import settings
from sextans.common import SessionEventStream, Uuid7
from sextans.contracts import SSEEvent, SSEEventType


class SessionReplayEventPublisher:
    """Publishes a control-plane-originated SSE event onto the session replay stream.

    The event uses the shared ``SSEEvent`` envelope and the same replay stream
    (bounded by maxlen and idle TTL) the runtime writes to, so the workbench
    receives it through the existing ``/api/sessions/{id}/events`` channel and
    reconnects can replay it with ``Last-Event-ID``.
    """

    MAXLEN = SessionEventStream.REPLAY_MAXLEN
    TTL_SECONDS = SessionEventStream.REPLAY_TTL_SECONDS

    def __init__(self, client: redis.Redis | None = None) -> None:
        self._redis = client or redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)

    def publish(
        self, *, session_id: UUID, event_type: SSEEventType, data: dict[str, Any]
    ) -> SSEEvent:
        event = SSEEvent(
            id=str(Uuid7.new()),
            type=event_type,
            session_id=str(session_id),
            data=data,
            created_at=datetime.now(UTC),
        )
        key = SessionEventStream.key(session_id)
        self._redis.xadd(
            key, {"event": event.model_dump_json()}, maxlen=self.MAXLEN, approximate=False
        )
        self._redis.expire(key, self.TTL_SECONDS)
        self._redis.zadd(
            SessionEventStream.registry_key(), {key: time.time() + self.TTL_SECONDS}
        )
        return event
