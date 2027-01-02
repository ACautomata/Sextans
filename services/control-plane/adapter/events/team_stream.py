from __future__ import annotations

import time
from datetime import UTC, datetime

import redis
from django.conf import settings
from django.db import connections
from sextans.common import SessionEventStream
from sextans.contracts import SSEEvent, SSEEventType


class TeamEventStream:
    """After-commit projection; TaskEvent/Inbox remains the authoritative event record."""

    def __init__(self, client=None) -> None:
        self._redis = client or redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)

    def publish(self, envelope) -> None:
        event = SSEEvent(
            id=envelope.event_id,
            type=(
                SSEEventType.GOAL_CHANGED if envelope.type == "goal.changed"
                else SSEEventType.TEAM_BOARD_UPDATED
            ),
            session_id=str(envelope.research_task_id),
            data={**envelope.payload, "sequence": envelope.sequence},
            created_at=datetime.now(UTC),
        )
        key = SessionEventStream.key(envelope.research_task_id)
        maxlen = SessionEventStream.REPLAY_MAXLEN
        ttl_seconds = SessionEventStream.REPLAY_TTL_SECONDS
        self._redis.xadd(key, {"event": event.model_dump_json()}, maxlen=maxlen, approximate=False)
        self._redis.expire(key, ttl_seconds)
        self._redis.zadd(SessionEventStream.registry_key(), {key: time.time() + ttl_seconds})

    def publish_pending(self, envelopes) -> int:
        count = 0
        for envelope in envelopes:
            self.publish(envelope)
            count += 1
        return count


class TeamStreamCommitPublisher:
    def on_commit(self, envelope) -> None:
        connection = connections["session"]
        connection.on_commit(lambda: TeamEventStream().publish(envelope))


TeamStreamPublisher = TeamStreamCommitPublisher()
