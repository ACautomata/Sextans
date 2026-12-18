from __future__ import annotations

import logging
import socket
import time
from typing import Any
from uuid import UUID

import redis
from application.session.use_case import RecordAssistantMessage
from django.conf import settings
from sextans_contracts import SSEEvent, SSEEventType

from adapter.db.repositories import DjangoSessionRepository

logger = logging.getLogger(__name__)

STREAM_PATTERN = "session:*:events"


class EventConsumer:
    """Reads runtime events from Redis Streams and persists assistant messages.

    Delivery is at-least-once: entries are acknowledged only after processing
    succeeds, idle pending entries are reclaimed with XAUTOCLAIM, and persisted
    messages carry the event id so redelivery is idempotent.
    """

    def __init__(
        self,
        redis_url: str | None = None,
        group: str | None = None,
        client: Any | None = None,
        record: RecordAssistantMessage | None = None,
        claim_idle_ms: int | None = None,
    ) -> None:
        self._redis = client or redis.Redis.from_url(
            redis_url or settings.REDIS_URL, decode_responses=True
        )
        self._group = group or settings.EVENT_CONSUMER_GROUP
        self._consumer = f"consumer-{socket.gethostname()}"
        self._record = record or RecordAssistantMessage(DjangoSessionRepository())
        self._claim_idle_ms = (
            claim_idle_ms if claim_idle_ms is not None else settings.EVENT_CLAIM_IDLE_MS
        )

    def _ensure_groups(self) -> list[str]:
        keys = list(self._redis.scan_iter(match=STREAM_PATTERN))
        for key in keys:
            try:
                self._redis.xgroup_create(key, self._group, id="0", mkstream=True)
            except redis.ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
        return keys

    def handle_event(self, event: SSEEvent) -> None:
        if event.type != SSEEventType.MESSAGE_COMPLETED:
            return
        tenant_id = UUID(event.data["tenant_id"])
        content = event.data.get("content") or []
        self._record.execute(tenant_id, UUID(event.session_id), content, event.id)

    def _process(self, response) -> int:
        processed = 0
        for stream, entries in response or []:
            acked: list[str] = []
            for entry_id, fields in entries:
                try:
                    raw = fields.get("event")
                    if raw is not None:
                        event = SSEEvent.model_validate_json(raw)
                        self.handle_event(event)
                    acked.append(entry_id)
                    processed += 1
                except Exception:
                    logger.exception("failed to process event %s", entry_id)
            if acked:
                self._redis.xack(stream, self._group, *acked)
        return processed

    def _reclaim(self, keys: list[str]) -> int:
        processed = 0
        for key in keys:
            result = self._redis.xautoclaim(
                key,
                self._group,
                self._consumer,
                min_idle_time=self._claim_idle_ms,
                start_id="0-0",
                count=50,
            )
            entries = result[1] if result else []
            processed += self._process([(key, entries)])
        return processed

    def poll_once(self, block_ms: int = 2000) -> int:
        keys = self._ensure_groups()
        if not keys:
            time.sleep(block_ms / 1000)
            return 0
        processed = self._reclaim(keys)
        response = self._redis.xreadgroup(
            self._group, self._consumer, {key: ">" for key in keys}, count=50, block=block_ms
        )
        return processed + self._process(response)

    def run_forever(self) -> None:
        logger.info("event consumer started (group=%s)", self._group)
        while True:
            try:
                self.poll_once()
            except Exception:
                logger.exception("event consumer loop error")
                time.sleep(2)
