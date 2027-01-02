from __future__ import annotations

import logging
from typing import Any

import redis
from application.events.model import EventInput
from django.conf import settings
from sextans.contracts import ActorKind, EventActor, SSEEvent, SSEEventType

from adapter.db.collaboration_repository import TeammateEventProjection
from adapter.db.event_repository import DjangoEventRepository
from adapter.events.team_stream import TeamEventStream

logger = logging.getLogger(__name__)


class TaskEventProjection:
    """Persists runtime facts into the same Inbox used by external MCP completions."""

    def __init__(self, events: DjangoEventRepository | None = None) -> None:
        self._events = events or DjangoEventRepository()
        self._teammates = TeammateEventProjection(self._events)

    @staticmethod
    def _actor(event: SSEEvent) -> EventActor:
        raw = event.data.get("actor")
        if isinstance(raw, dict):
            kind = raw.get("kind")
            actor_id = raw.get("id")
        else:
            kind = event.data.get("actor_kind")
            actor_id = event.data.get("actor_id")
        return EventActor(
            kind=kind or "main_assistant",
            id=str(actor_id or "main"),
        )

    def handle(self, event: SSEEvent) -> None:
        actor = self._actor(event)
        if event.type == SSEEventType.RUN_COMPLETED and ActorKind.is_main_assistant(actor.kind):
            # Runtime and database leases have different lifetimes. A terminal
            # event releases only its own still-active database lease; a delayed
            # event can never clear the next run's claim.
            self._events.release_run(event.session_id, event.data["run_id"])
        if (
            event.type
            in {
                SSEEventType.RUN_COMPLETED,
                SSEEventType.MESSAGE_COMPLETED,
                SSEEventType.SESSION_STATUS,
                SSEEventType.TOOL_CALL_STARTED,
                SSEEventType.TOOL_CALL_COMPLETED,
                SSEEventType.REVIEW_DECIDED,
                SSEEventType.ERROR,
            }
            and ActorKind.is_teammate(actor.kind)
        ):
            self._teammates.handle(event)
            return
        mapping = {
            SSEEventType.OPERATION_STARTED: "mcp.operation.started",
            SSEEventType.OPERATION_WAITING: "main.wait_requested",
            SSEEventType.OPERATION_COMPLETED: "mcp.operation.completed",
            SSEEventType.MEMORY_CARD_WRITTEN: "memory.card.written",
            SSEEventType.MEMORY_CARD_TOMBSTONED: "memory.card.tombstoned",
            SSEEventType.MEMORY_CARD_SUGGESTED: "memory.card.suggested",
            SSEEventType.MEMORY_CARD_DECIDED: "memory.card.decided",
            SSEEventType.MCP_DECLARATION: "mcp.declaration",
        }
        if event.type not in mapping:
            return
        source = EventInput(
            research_task_id=event.session_id,
            actor_kind=actor.kind,
            actor_id=actor.id,
            type=mapping[event.type],
            correlation_id=event.data.get("correlation_id", event.data.get("run_id", event.id)),
            causal_id=event.data.get("causal_id", event.data.get("run_id")),
            event_id=event.id,
            payload=event.data,
        )
        if event.type in {
            SSEEventType.MEMORY_CARD_WRITTEN,
            SSEEventType.MEMORY_CARD_TOMBSTONED,
        }:
            self._events.receive_notification(source)
            return
        if event.type == SSEEventType.OPERATION_WAITING:
            self._events.wait_for_operations(event.session_id, event.data["run_id"], source)
            return
        self._events.receive(source)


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
        self._team_stream = TeamEventStream(client)
        self._redis = client or redis.Redis.from_url(
            redis_url or settings.REDIS_URL, decode_responses=True
        )

    def publish_pending(self) -> int:
        count = 0
        for row in self._events.list_pending_task_events(50):
            self._redis.xadd(self.STREAM, {"event": row.event.model_dump_json()})
            if row.event.type == "goal.changed" or row.event.type.startswith(
                ("team.task.", "collaboration.message.")
            ):
                self._team_stream.publish(row.event)
            self._events.mark_task_event_published(row.event.event_id)
            count += 1
        return count

    def poll_once(self) -> int:
        return self.publish_pending()
