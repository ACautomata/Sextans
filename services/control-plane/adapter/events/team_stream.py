from __future__ import annotations

import time
from datetime import UTC, datetime

from django.conf import settings
from sextans_common import SessionEventStream
from sextans_contracts import SSEEvent, SSEEventType


class TeamEventStream:
    """After-commit projection; TaskEvent/Inbox remains the authoritative event record."""

    def __init__(self, client=None) -> None:
        import redis

        self._redis = client or redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)

    def publish(self, envelope) -> None:
        event = SSEEvent(
            id=envelope.event_id,
            type=SSEEventType.TEAM_BOARD_UPDATED,
            session_id=str(envelope.research_task_id),
            data={**envelope.payload, "sequence": envelope.sequence},
            created_at=datetime.now(UTC),
        )
        key = SessionEventStream.key(envelope.research_task_id)
        self._redis.xadd(key, {"event": event.model_dump_json()}, maxlen=1000, approximate=False)
        self._redis.expire(key, 3600)
        self._redis.zadd(SessionEventStream.registry_key(), {key: time.time() + 3600})

    def publish_pending(self, envelopes) -> int:
        count = 0
        for envelope in envelopes:
            self.publish(envelope)
            count += 1
        return count


class TeamStreamPublisher:
    @staticmethod
    def on_commit(envelope) -> None:
        connection = __import__("django.db", fromlist=["connections"]).connections["session"]
        connection.on_commit(lambda: TeamEventStream().publish(envelope))
