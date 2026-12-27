from __future__ import annotations

import asyncio
import logging
import socket
from typing import Any, Protocol
from uuid import UUID

import redis.asyncio as aioredis
from langchain_core.messages import AIMessage
from sextans.common import HandoffEventStream, Uuid7
from sextans.contracts import (
    HandoffConfirmedEvent,
    RunState,
    SessionStatusData,
    SSEEventType,
)

from runtime.app.events import EventWriter

logger = logging.getLogger(__name__)


class HandoffInitializationError(Exception):
    """Raised when initializing a downstream session from a handoff document fails."""


class HandoffInitializer(Protocol):
    async def initialize(
        self, event: HandoffConfirmedEvent, run_id: str | None = None
    ) -> bool: ...


class RuntimeHandoffInitializer:
    """Initializes the downstream thread from a handoff document and runs its first turn."""

    def __init__(self, graph: Any, orchestrator: Any) -> None:
        self._graph = graph
        self._orchestrator = orchestrator

    @staticmethod
    def _config(session_id: UUID) -> dict[str, Any]:
        return {"configurable": {"thread_id": str(session_id)}}

    @staticmethod
    def _has_completed_reply(existing_messages: list[Any]) -> bool:
        return any(
            isinstance(message, AIMessage) and not getattr(message, "tool_calls", None)
            for message in existing_messages
        )

    async def initialize(
        self, event: HandoffConfirmedEvent, run_id: str | None = None
    ) -> bool:
        session_id = UUID(event.to_session_id)
        snapshot = await self._graph.aget_state(self._config(session_id))
        values = snapshot.values or {}
        handoff_context = bool(values.get("handoff_context"))
        init_status = values.get("handoff_init_status")
        if init_status == "completed":
            return False
        if snapshot.interrupts or values.get("pending_waits"):
            return False
        if handoff_context and init_status != "pending":
            existing_messages = list(values.get("messages") or [])
            if self._has_completed_reply(existing_messages):
                return False
        try:
            await self._orchestrator.run_handoff_init(
                event,
                run_id or str(Uuid7.new()),
                resume_existing=handoff_context,
            )
        except Exception as exc:
            raise HandoffInitializationError(str(exc)) from exc
        return True


class HandoffConsumer:
    """Consumes confirmed handoff events from Redis Streams and initializes downstream sessions.

    Delivery is at-least-once: entries are acknowledged after handling, redelivery is
    deduplicated by event id, and a failed initialization emits ``initializing_failed``
    so the control plane can offer a retry without losing the handoff document.
    """

    def __init__(
        self,
        initializer: HandoffInitializer,
        events: EventWriter,
        *,
        redis_url: str | None = None,
        client: Any | None = None,
        group: str = "agent-runtime",
        claim_idle_ms: int = 60000,
    ) -> None:
        self._initializer = initializer
        self._events = events
        self._client = client
        self._redis_url = redis_url
        self._group = group
        self._consumer = f"runtime-{socket.gethostname()}"
        self._claim_idle_ms = claim_idle_ms
        self._processed: set[str] = set()

    def _redis(self) -> Any:
        if self._client is None:
            self._client = aioredis.from_url(
                self._redis_url or "redis://localhost:6379/0", decode_responses=True
            )
        return self._client

    async def _emit_terminal_status(
        self, event: HandoffConfirmedEvent, run_id: str, state: RunState
    ) -> None:
        await self._events.emit(
            UUID(event.to_session_id),
            SSEEventType.SESSION_STATUS,
            SessionStatusData(
                tenant_id=event.tenant_id,
                run_id=run_id,
                status=state,
            ).model_dump(mode="json"),
        )

    async def _emit_initializing_failed(
        self, event: HandoffConfirmedEvent, run_id: str
    ) -> None:
        await self._emit_terminal_status(event, run_id, RunState.INITIALIZING_FAILED)

    async def handle_event(self, event_id: str, raw: str) -> bool:
        if event_id in self._processed:
            return False
        event = HandoffConfirmedEvent.model_validate_json(raw)
        run_id = str(Uuid7.new())
        try:
            self._processed.add(event_id)
            initialized = await self._initializer.initialize(event, run_id)
        except Exception:
            self._processed.discard(event_id)
            logger.exception("handoff initialization failed for session %s", event.to_session_id)
            await self._emit_initializing_failed(event, run_id)
            return False
        if not initialized:
            logger.info("handoff event %s already initialized", event_id)
            # A declined retry still ends its run with a terminal status so the
            # control plane never leaves the session waiting in initializing.
            await self._emit_terminal_status(event, run_id, RunState.IDLE)
        return initialized

    async def _ensure_group(self, client: Any) -> None:
        try:
            await client.xgroup_create(
                HandoffEventStream.key(), self._group, id="0", mkstream=True
            )
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def _process(self, response: Any) -> int:
        processed = 0
        for _stream, entries in response or []:
            acked: list[str] = []
            for entry_id, fields in entries:
                try:
                    event_id = fields.get("event_id") or entry_id
                    raw = fields.get("event")
                    if raw is not None:
                        await self.handle_event(str(event_id), raw)
                    acked.append(entry_id)
                    processed += 1
                except Exception:
                    logger.exception("failed to process handoff event %s", entry_id)
            if acked:
                await self._redis().xack(HandoffEventStream.key(), self._group, *acked)
        return processed

    async def _reclaim(self, client: Any) -> int:
        result = await client.xautoclaim(
            HandoffEventStream.key(),
            self._group,
            self._consumer,
            min_idle_time=self._claim_idle_ms,
            start_id="0-0",
            count=50,
        )
        entries = result[1] if result else []
        return await self._process([(HandoffEventStream.key(), entries)])

    async def poll_once(self, block_ms: int = 2000) -> int:
        client = self._redis()
        await self._ensure_group(client)
        reclaimed = await self._reclaim(client)
        response = await client.xreadgroup(
            self._group,
            self._consumer,
            {HandoffEventStream.key(): ">"},
            count=50,
            block=block_ms,
        )
        return reclaimed + await self._process(response)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def run_forever(self) -> None:
        logger.info("handoff consumer started (group=%s)", self._group)
        while True:
            try:
                await self.poll_once()
            except Exception:
                logger.exception("handoff consumer loop error")
                await asyncio.sleep(2)
