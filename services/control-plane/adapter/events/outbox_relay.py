from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

import redis
from application.handoff.model import OutboxEvent
from django.conf import settings

from adapter.db.handoff_repository import DjangoOutboxRepository

logger = logging.getLogger(__name__)


class OutboxRelay:
    """Polls pending outbox rows and publishes them to Redis Streams (at-least-once)."""

    def __init__(
        self,
        outbox: Any | None = None,
        redis_url: str | None = None,
        client: Any | None = None,
        stream: str | None = None,
        batch_size: int = 50,
    ) -> None:
        self._outbox = outbox or DjangoOutboxRepository()
        self._redis = client or redis.Redis.from_url(
            redis_url or settings.REDIS_URL, decode_responses=True
        )
        self._stream = stream or settings.HANDOFF_STREAM
        self._batch_size = batch_size

    def publish_event(self, event: OutboxEvent) -> str:
        entry_id = self._redis.xadd(
            self._stream,
            {
                "event_id": str(event.id),
                "event_type": event.event_type,
                "event": json.dumps(event.payload, ensure_ascii=False),
            },
        )
        return str(entry_id)

    def poll_once(self) -> int:
        events = self._outbox.list_pending(self._batch_size)
        published = 0
        for event in events:
            try:
                self.publish_event(event)
            except Exception:
                logger.exception("failed to publish outbox event %s", event.id)
                self._outbox.record_failure(event.id, datetime.now(UTC))
                continue
            self._outbox.mark_published(event.id, datetime.now(UTC))
            published += 1
        return published

    def run_forever(self, interval_seconds: float = 1.0) -> None:
        logger.info("outbox relay started (stream=%s)", self._stream)
        while True:
            try:
                self.poll_once()
            except Exception:
                logger.exception("outbox relay loop error")
            time.sleep(interval_seconds)
