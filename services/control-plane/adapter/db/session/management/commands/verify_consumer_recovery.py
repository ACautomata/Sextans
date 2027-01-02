from __future__ import annotations

import json
import os
import uuid

from django.core.management.base import BaseCommand, CommandError
from sextans.contracts import SCHEMA_VERSION, SSEEvent, SSEEventType

from adapter.db.session.models import TaskEvent
from adapter.events.consumer import EventConsumer


class Command(BaseCommand):
    help = "Replay a processed task event through the real stream consumer"

    def handle(self, *args, **options) -> None:
        event_id = os.environ.get("VERIFY_EVENT_ID", "")
        if not event_id:
            raise CommandError("VERIFY_EVENT_ID is required")
        try:
            stored = TaskEvent.objects.using("session").get(event_id=event_id)
        except TaskEvent.DoesNotExist as exc:
            raise CommandError("processed event not found") from exc
        payload = dict(stored.payload)
        if stored.event_type == "memory.card.written":
            event_type = SSEEventType.MEMORY_CARD_WRITTEN
        elif stored.event_type == "memory.card.tombstoned":
            event_type = SSEEventType.MEMORY_CARD_TOMBSTONED
        else:
            raise CommandError("verification selects a side-effect-free memory card event")
        envelope = SSEEvent(
            id=stored.event_id,
            type=event_type,
            session_id=str(stored.task_id),
            schema_version=SCHEMA_VERSION,
            created_at=stored.occurred_at,
            data=payload,
        )
        stream = f"recovery-verification:{uuid.uuid4()}"
        registry = f"recovery-verification:registry:{uuid.uuid4()}"
        consumer = EventConsumer(
            group=f"recovery-verification:{uuid.uuid4()}", registry_key=registry
        )
        consumer.redis_client.xadd(
            stream,
            {"event": envelope.model_dump_json(), "replay_id": "0-0"},
        )
        consumer.redis_client.zadd(registry, {stream: 4_102_444_800})
        # Normal consumers cannot discover this private registry. Processing still
        # uses the real consumer transaction, durable Inbox, and acknowledgement path.
        try:
            processed = consumer.poll_once(block_ms=0)
            if processed != 1:
                raise CommandError(f"expected one idempotent replay, processed={processed}")
            pending = consumer.redis_client.xpending(stream, consumer._group)
            if pending["pending"] != 0:
                raise CommandError("recovery verification cursor did not acknowledge the event")
            self.stdout.write(json.dumps({"processed": processed, "pending": pending["pending"]}))
        finally:
            consumer.redis_client.delete(stream)
            consumer.redis_client.zrem(registry, stream)
