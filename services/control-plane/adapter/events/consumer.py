from __future__ import annotations

import logging
import socket
import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import redis
from application.artifact.use_case import RecordArtifact
from application.audit.recorder import AuditEntry, AuditRecorder, LoggingAuditRecorder
from application.session.use_case import (
    RecordAssistantMessage,
    RecordSessionStatus,
    RecordSkillActivation,
    RecordToolCall,
)
from django.conf import settings
from sextans_common import SessionEventStream
from sextans_contracts import (
    ArtifactCreatedData,
    ErrorEventData,
    InterruptAction,
    InterruptRequestedData,
    InterruptResolvedData,
    ReviewDecision,
    ReviewDecisionData,
    SessionStatusData,
    SkillActivationData,
    SSEEvent,
    SSEEventType,
    ToolCallCompletedData,
    ToolCallStartedData,
    ToolCallStatus,
)

from adapter.db.artifact_repository import DjangoArtifactRepository
from adapter.db.repositories import DjangoSessionRepository

logger = logging.getLogger(__name__)

CONSUMER_NAME = f"consumer-{socket.gethostname()}"


class EventStreamRegistry:
    """Discovers active session event streams and creates consumer groups once per stream.

    The agent runtime registers each session stream in a Redis sorted set scored by the
    stream's expiry time, so the consumer finds new streams without scanning the
    keyspace and expired streams prune themselves.
    """

    def __init__(self, client: Any, group: str) -> None:
        self._redis = client
        self._group = group
        self._known: set[str] = set()

    def _create_group(self, key: str) -> bool:
        try:
            self._redis.xgroup_create(key, self._group, id="0")
        except redis.ResponseError as exc:
            message = str(exc)
            if "BUSYGROUP" in message:
                return True
            if "requires the key to exist" in message:
                return False
            raise
        return True

    def discover(self) -> list[str]:
        now = time.time()
        registry = SessionEventStream.registry_key()
        self._redis.zremrangebyscore(registry, "-inf", now)
        active = set(self._redis.zrangebyscore(registry, now, "+inf"))
        for key in active - self._known:
            if not self._redis.exists(key) or not self._create_group(key):
                self._redis.zrem(registry, key)
                active.discard(key)
        self._known = active
        return sorted(active)

    def forget(self) -> None:
        self._known.clear()


class EventConsumer:
    """Reads runtime events from Redis Streams and persists messages, tool calls, and audit.

    Delivery is at-least-once: entries are acknowledged only after processing
    succeeds, idle pending entries are reclaimed with XAUTOCLAIM, and persisted
    records are keyed by event id / tool call id so redelivery is idempotent.
    """

    def __init__(
        self,
        redis_url: str | None = None,
        group: str | None = None,
        client: Any | None = None,
        record: RecordAssistantMessage | None = None,
        audit: AuditRecorder | None = None,
        tool_calls: RecordToolCall | None = None,
        status: RecordSessionStatus | None = None,
        artifacts: RecordArtifact | None = None,
        skill_activations: RecordSkillActivation | None = None,
        claim_idle_ms: int | None = None,
    ) -> None:
        self._redis = client or redis.Redis.from_url(
            redis_url or settings.REDIS_URL, decode_responses=True
        )
        self._group = group or settings.EVENT_CONSUMER_GROUP
        self._record = record or RecordAssistantMessage(DjangoSessionRepository())
        self._audit = audit or LoggingAuditRecorder()
        self._tool_calls = tool_calls or RecordToolCall(DjangoSessionRepository())
        self._status = status or RecordSessionStatus(DjangoSessionRepository())
        self._artifacts = artifacts or RecordArtifact(DjangoArtifactRepository())
        self._skill_activations = skill_activations or RecordSkillActivation(
            DjangoSessionRepository()
        )
        self._claim_idle_ms = (
            claim_idle_ms if claim_idle_ms is not None else settings.EVENT_CLAIM_IDLE_MS
        )
        self._streams = EventStreamRegistry(self._redis, self._group)

    @property
    def redis_client(self) -> Any:
        return self._redis

    def _ensure_groups(self) -> list[str]:
        return self._streams.discover()

    def handle_event(self, event: SSEEvent, entry_id: str | None = None) -> None:
        if event.type == SSEEventType.MESSAGE_COMPLETED:
            self._handle_message_completed(event, entry_id)
            return
        if event.type == SSEEventType.SESSION_STATUS:
            self._handle_session_status(event)
            return
        if event.type == SSEEventType.ERROR:
            self._handle_error(event)
            return
        handlers = {
            SSEEventType.REVIEW_DECIDED: self._handle_review_decided,
            SSEEventType.TOOL_CALL_STARTED: self._handle_tool_call_started,
            SSEEventType.TOOL_CALL_COMPLETED: self._handle_tool_call_completed,
            SSEEventType.INTERRUPT_REQUESTED: self._handle_interrupt_requested,
            SSEEventType.INTERRUPT_RESOLVED: self._handle_interrupt_resolved,
            SSEEventType.ARTIFACT_CREATED: self._handle_artifact_created,
            SSEEventType.SKILL_ACTIVATED: self._handle_skill_activation,
            SSEEventType.SKILL_DEACTIVATED: self._handle_skill_activation,
        }
        handler = handlers.get(event.type)
        if handler is not None:
            handler(event)

    def _handle_message_completed(self, event: SSEEvent, entry_id: str | None = None) -> None:
        tenant_id = UUID(event.data["tenant_id"])
        content = event.data.get("content") or []
        status = event.data.get("status", "completed")
        self._record.execute(
            tenant_id,
            UUID(event.session_id),
            content,
            event.id,
            status=status,
            stream_id=entry_id,
        )

    def _handle_session_status(self, event: SSEEvent) -> None:
        data = SessionStatusData.model_validate(event.data)
        self._status.execute(
            UUID(data.tenant_id), UUID(event.session_id), data.status.value
        )

    def _handle_error(self, event: SSEEvent) -> None:
        data = ErrorEventData.model_validate(event.data)
        tenant_id = UUID(data.tenant_id)
        self._status.execute(tenant_id, UUID(event.session_id), "idle")
        self._audit.record(
            AuditEntry(
                tenant_id=tenant_id,
                action="run.failed",
                resource_type="session",
                resource_id=event.session_id,
                outcome="error",
                detail={"run_id": data.run_id, "code": data.code.value},
            )
        )

    def _handle_review_decided(self, event: SSEEvent) -> None:
        data = ReviewDecisionData.model_validate(event.data)
        tenant_id = UUID(data.tenant_id)
        self._tool_calls.review_decided(
            tenant_id=tenant_id,
            session_id=UUID(event.session_id),
            tool_call_id=data.tool_call_id,
            tool_name=data.tool_name,
            mcp_server=data.mcp_server,
            input=data.input,
            decision=data.decision.value,
            reason=data.reason,
            now=datetime.now(UTC),
        )
        self._audit.record(
            AuditEntry(
                tenant_id=tenant_id,
                action="tool_call.reviewed",
                resource_type="tool_call",
                resource_id=f"{event.session_id}:{data.tool_call_id}",
                outcome="denied" if data.decision == ReviewDecision.DENY else "success",
                detail={
                    "tool_call_id": data.tool_call_id,
                    "tool_name": data.tool_name,
                    "mcp_server": data.mcp_server,
                    "decision": data.decision.value,
                    "reason": data.reason,
                    "rule": data.rule,
                    "review_mode": data.review_mode.value,
                },
            )
        )

    def _handle_tool_call_started(self, event: SSEEvent) -> None:
        data = ToolCallStartedData.model_validate(event.data)
        self._tool_calls.started(
            tenant_id=UUID(data.tenant_id),
            session_id=UUID(event.session_id),
            tool_call_id=data.tool_call_id,
            tool_name=data.tool_name,
            mcp_server=data.mcp_server,
            input=data.input,
            review_result=data.review_result.value,
            now=datetime.now(UTC),
        )

    def _handle_tool_call_completed(self, event: SSEEvent) -> None:
        data = ToolCallCompletedData.model_validate(event.data)
        tenant_id = UUID(data.tenant_id)
        self._tool_calls.completed(
            tenant_id=tenant_id,
            session_id=UUID(event.session_id),
            tool_call_id=data.tool_call_id,
            tool_name=data.tool_name,
            status=data.status.value,
            output=data.output,
            error=data.error,
            duration_ms=data.duration_ms,
            review_result=data.review_result.value,
            now=datetime.now(UTC),
        )
        self._audit.record(
            AuditEntry(
                tenant_id=tenant_id,
                action="tool_call.completed",
                resource_type="tool_call",
                resource_id=f"{event.session_id}:{data.tool_call_id}",
                outcome="success" if data.status == ToolCallStatus.SUCCESS else "error",
                detail={
                    "tool_call_id": data.tool_call_id,
                    "tool_name": data.tool_name,
                    "status": data.status.value,
                    "duration_ms": data.duration_ms,
                    "review_result": data.review_result.value,
                },
            )
        )

    def _handle_interrupt_requested(self, event: SSEEvent) -> None:
        data = InterruptRequestedData.model_validate(event.data)
        self._audit.record(
            AuditEntry(
                tenant_id=UUID(data.tenant_id),
                action="review.interrupt_requested",
                resource_type="session",
                resource_id=event.session_id,
                outcome="success",
                detail={
                    "interrupt_id": data.interrupt_id,
                    "reviews": [
                        {
                            "tool_call_id": item.tool_call_id,
                            "tool_name": item.tool_name,
                            "reason": item.reason,
                        }
                        for item in data.reviews
                    ],
                },
            )
        )

    def _handle_interrupt_resolved(self, event: SSEEvent) -> None:
        data = InterruptResolvedData.model_validate(event.data)
        self._audit.record(
            AuditEntry(
                tenant_id=UUID(data.tenant_id),
                action="review.interrupt_resolved",
                resource_type="session",
                resource_id=event.session_id,
                outcome="denied" if data.action == InterruptAction.REJECT else "success",
                detail={
                    "interrupt_id": data.interrupt_id,
                    "action": data.action.value,
                    "decisions": [
                        {
                            "tool_call_id": item.tool_call_id,
                            "tool_name": item.tool_name,
                            "decision": item.decision.value,
                            "reason": item.reason,
                            "rule": item.rule,
                        }
                        for item in data.decisions
                    ],
                },
            )
        )

    def _handle_artifact_created(self, event: SSEEvent) -> None:
        data = ArtifactCreatedData.model_validate(event.data)
        tenant_id = UUID(data.tenant_id)
        artifact = self._artifacts.execute(
            tenant_id=tenant_id,
            session_id=UUID(event.session_id),
            artifact_id=UUID(data.artifact_id),
            artifact_type=data.artifact_type.value,
            title=data.title,
            summary=data.summary,
            payload=data.payload,
        )
        self._audit.record(
            AuditEntry(
                tenant_id=tenant_id,
                action="artifact.created",
                resource_type="artifact",
                resource_id=artifact.id,
                outcome="success",
                detail={
                    "session_id": event.session_id,
                    "artifact_type": artifact.artifact_type,
                    "title": artifact.title,
                    "tool_call_id": data.tool_call_id,
                },
            )
        )

    def _handle_skill_activation(self, event: SSEEvent) -> None:
        data = SkillActivationData.model_validate(event.data)
        tenant_id = UUID(data.tenant_id)
        self._skill_activations.execute(
            tenant_id,
            UUID(event.session_id),
            event.id,
            data.skill_id,
            data.name,
            data.action,
        )
        self._audit.record(
            AuditEntry(
                tenant_id=tenant_id,
                action=f"skill.{data.action}",
                resource_type="session",
                resource_id=event.session_id,
                outcome="success",
                detail={
                    "skill_id": data.skill_id,
                    "name": data.name,
                    "active_skills": data.active_skills,
                },
            )
        )

    def _process(self, response) -> int:
        processed = 0
        for stream, entries in response or []:
            acked: list[str] = []
            for entry_id, fields in entries:
                try:
                    raw = fields.get("event")
                    if raw is not None:
                        event = SSEEvent.model_validate_json(raw)
                        self.handle_event(event, entry_id)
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
                CONSUMER_NAME,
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
        try:
            response = self._redis.xreadgroup(
                self._group, CONSUMER_NAME, {key: ">" for key in keys}, count=50, block=block_ms
            )
        except redis.ResponseError as exc:
            if "NOGROUP" not in str(exc):
                raise
            self._streams.forget()
            return processed
        return processed + self._process(response)

    def run_forever(self) -> None:
        logger.info("event consumer started (group=%s)", self._group)
        while True:
            try:
                self.poll_once()
            except Exception:
                logger.exception("event consumer loop error")
                time.sleep(2)
