from __future__ import annotations

import logging
from typing import Any

import redis
from application.events.model import EventInput
from django.conf import settings
from sextans_contracts import SSEEvent, SSEEventType

from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import Session

logger = logging.getLogger(__name__)


class TaskEventProjection:
    """Persists runtime facts into the same Inbox used by external MCP completions."""

    def __init__(self, events: DjangoEventRepository | None = None) -> None:
        self._events = events or DjangoEventRepository()

    def handle(self, event: SSEEvent) -> None:
        mapping = {
            SSEEventType.OPERATION_STARTED: "mcp.operation.started",
            SSEEventType.OPERATION_WAITING: "main.wait_requested",
            SSEEventType.OPERATION_COMPLETED: "mcp.operation.completed",
        }
        if event.type == SSEEventType.OPERATION_WAITING:
            Session.objects.using("session").filter(id=event.session_id).update(
                waiting_for=[{"operation_id": item} for item in event.data.get("operation_ids", [])]
            )
        if event.type not in mapping:
            return
        self._events.receive(
            EventInput(
                research_task_id=event.session_id,
                actor_kind="mcp" if "operation" in event.type else "main_assistant",
                actor_id=event.data.get("tool_name", "main"),
                type=mapping[event.type],
                correlation_id=event.data.get("correlation_id", event.data.get("run_id", event.id)),
                causal_id=event.data.get("run_id"),
                event_id=event.id,
                payload=event.data,
            )
        )


class TaskEventOutboxRelay:
    """Recovers committed task events after Redis restart without making Redis authoritative."""

    STREAM = "research-task:events"

    def __init__(
        self,
        events: DjangoEventRepository | None = None,
        *,
        client: Any = None,
        redis_url: str | None = None,
    ) -> None:
        self._events = events or DjangoEventRepository()
        self._redis = client or redis.Redis.from_url(
            redis_url or settings.REDIS_URL, decode_responses=True
        )

    def publish_pending(self) -> int:
        count = 0
        for row in self._events.list_pending_task_events(50):
            self._redis.xadd(self.STREAM, {"event": row.event.model_dump_json()})
            self._events.mark_task_event_published(row.event.event_id)
            count += 1
        return count

    def poll_once(self) -> int:
        return self.publish_pending()
