from __future__ import annotations

import logging
import socket
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import redis
from application.artifact.model import ArtifactError
from application.artifact.use_case import RecordArtifact
from application.artifact.validation import AuthoritativeArtifactValidation
from application.audit.model import AuditAction, AuditError, AuditOutcome
from application.audit.repository import AuditSink
from application.audit.use_case import AuditRecorder
from application.handoff.model import HandoffError
from application.identity.model import IdentityError
from application.session.confirmation import ConfirmationRepository
from application.session.model import SessionError
from application.session.use_case import (
    RecordAssistantMessage,
    RecordSessionStatus,
    RecordSkillActivation,
    RecordToolCall,
)
from django.conf import settings
from django.db import close_old_connections
from pydantic import ValidationError
from sextans.common import SessionEventStream
from sextans.contracts import (
    ActorKind,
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
from adapter.db.confirmation_repository import DjangoConfirmationRepository
from adapter.db.repositories import DjangoAuditRepository, DjangoSessionRepository
from adapter.domain.mcp_validation import McpValidationAuthorizer
from adapter.events.task_events import TaskEventProjection

logger = logging.getLogger(__name__)

CONSUMER_NAME = f"consumer-{socket.gethostname()}"


class EventStreamRegistry:
    """Discovers active durable session event streams and creates consumer groups.

    The agent runtime writes events required for persistence to a durable stream per
    session (separate from the bounded SSE replay stream) and registers it in a Redis
    sorted set scored by the stream's expiry time, so the consumer finds new streams
    without scanning the keyspace and expired streams prune themselves.
    """

    def __init__(self, client: Any, group: str, registry_key: str | None = None) -> None:
        self._redis = client
        self._group = group
        self._registry = registry_key or SessionEventStream.durable_registry_key()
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
        self._redis.zremrangebyscore(self._registry, "-inf", now)
        active = set(self._redis.zrangebyscore(self._registry, now, "+inf"))
        for key in active - self._known:
            if not self._redis.exists(key) or not self._create_group(key):
                self._redis.zrem(self._registry, key)
                active.discard(key)
        self._known = active
        return sorted(active)

    def forget(self) -> None:
        self._known.clear()


# Errors that will fail the same way on every redelivery: malformed payloads,
# invalid input, and domain rule violations. Anything else is treated as an
# infrastructure failure and left pending for retry.
PERMANENT_ERRORS = (
    ValidationError,
    SessionError,
    HandoffError,
    ArtifactError,
    AuditError,
    IdentityError,
    ValueError,
    KeyError,
)


@dataclass(frozen=True)
class EventRetryPolicy:
    claim_idle_ms: int
    max_deliveries: int
    dead_letter_stream: str


class SessionEventProjector:
    """Persists runtime events into control-plane read models and audit facts."""

    def __init__(
        self,
        *,
        record: RecordAssistantMessage,
        audit: AuditSink,
        tool_calls: RecordToolCall,
        status: RecordSessionStatus,
        artifacts: RecordArtifact,
        artifact_validation: AuthoritativeArtifactValidation,
        skill_activations: RecordSkillActivation,
        confirmations: DjangoConfirmationRepository,
    ) -> None:
        self._record = record
        self._audit = audit
        self._tool_calls = tool_calls
        self._status = status
        self._artifacts = artifacts
        self._artifact_validation = artifact_validation
        self._skill_activations = skill_activations
        self._confirmations = confirmations

    def message_completed(self, event: SSEEvent, entry_id: str | None = None) -> None:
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

    def session_status(self, event: SSEEvent) -> None:
        data = SessionStatusData.model_validate(event.data)
        self._status.execute(
            UUID(data.tenant_id),
            UUID(event.session_id),
            data.status.value,
            data.run_id,
            occurred_at=event.created_at,
        )

    def error(self, event: SSEEvent) -> None:
        data = ErrorEventData.model_validate(event.data)
        tenant_id = UUID(data.tenant_id)
        self._status.execute(
            tenant_id, UUID(event.session_id), "idle", data.run_id, failure=data.code.value
        )
        # A superseded run's failure remains an audit fact even when its idle is stale.
        self._audit.record(
            event_id=event.id,
            tenant_id=tenant_id,
            actor_id=None,
            action=AuditAction.RUN_FAILED,
            outcome=AuditOutcome.ERROR,
            resource_type="session",
            resource_id=UUID(event.session_id),
            detail={"run_id": data.run_id, "code": data.code.value},
        )

    def review_decided(self, event: SSEEvent) -> None:
        data = ReviewDecisionData.model_validate(event.data)
        tenant_id = UUID(data.tenant_id)
        tool_call = self._tool_calls.review_decided(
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
            event_id=event.id,
            tenant_id=tenant_id,
            actor_id=None,
            action=AuditAction.TOOL_CALL_REVIEWED,
            outcome=(
                AuditOutcome.DENIED
                if data.decision == ReviewDecision.DENY
                else AuditOutcome.SUCCESS
            ),
            resource_type="tool_call",
            resource_id=getattr(tool_call, "id", None),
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

    def tool_call_started(self, event: SSEEvent) -> None:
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

    def tool_call_completed(self, event: SSEEvent) -> None:
        data = ToolCallCompletedData.model_validate(event.data)
        tenant_id = UUID(data.tenant_id)
        tool_call = self._tool_calls.completed(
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
            event_id=event.id,
            tenant_id=tenant_id,
            actor_id=None,
            action=AuditAction.TOOL_CALL_COMPLETED,
            outcome=(
                AuditOutcome.SUCCESS
                if data.status == ToolCallStatus.SUCCESS
                else AuditOutcome.ERROR
            ),
            resource_type="tool_call",
            resource_id=getattr(tool_call, "id", None),
            detail={
                "tool_call_id": data.tool_call_id,
                "tool_name": data.tool_name,
                "status": data.status.value,
                "duration_ms": data.duration_ms,
                "review_result": data.review_result.value,
            },
        )

    def interrupt_requested(self, event: SSEEvent) -> None:
        self._confirmations.record_requested(event)
        data = InterruptRequestedData.model_validate(event.data)
        self._audit.record(
            event_id=event.id,
            tenant_id=UUID(data.tenant_id),
            actor_id=None,
            action=AuditAction.REVIEW_INTERRUPT_REQUESTED,
            outcome=AuditOutcome.SUCCESS,
            resource_type="session",
            resource_id=UUID(event.session_id),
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

    def interrupt_resolved(self, event: SSEEvent) -> None:
        self._confirmations.record_resolved(event)
        data = InterruptResolvedData.model_validate(event.data)
        self._audit.record(
            event_id=event.id,
            tenant_id=UUID(data.tenant_id),
            actor_id=None,
            action=AuditAction.REVIEW_INTERRUPT_RESOLVED,
            outcome=(
                AuditOutcome.DENIED
                if data.action == InterruptAction.REJECT
                else AuditOutcome.SUCCESS
            ),
            resource_type="session",
            resource_id=UUID(event.session_id),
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

    def artifact_created(self, event: SSEEvent) -> None:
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
            refs=data.refs,
            supersedes_artifact_id=data.supersedes_artifact_id,
            revision=data.revision,
            card=(
                {
                    "schema_version": data.schema_version,
                    "artifact_type": data.artifact_type.value,
                    "artifact_id": data.artifact_id,
                    "title": data.title,
                    "summary": data.summary,
                    "payload": data.payload,
                    "refs": data.refs,
                    "supersedes_artifact_id": data.supersedes_artifact_id,
                    "revision": data.revision,
                    "validation": (
                        data.validation.model_dump(mode="json")
                        if data.validation is not None
                        else None
                    ),
                    "validation_state": data.validation_state.value,
                }
                if data.validation is not None
                else None
            ),
            validation_state=data.validation_state.value,
            validation_report=(
                data.validation.model_dump(mode="json") if data.validation else None
            ),
        )
        self._audit.record(
            event_id=event.id,
            tenant_id=tenant_id,
            actor_id=None,
            action=AuditAction.ARTIFACT_CREATED,
            outcome=AuditOutcome.SUCCESS,
            resource_type="artifact",
            resource_id=artifact.id,
            detail={
                "session_id": event.session_id,
                "artifact_type": artifact.artifact_type,
                "title": artifact.title,
                "tool_call_id": data.tool_call_id,
            },
        )

    def skill_activation(self, event: SSEEvent) -> None:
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
        action = (
            AuditAction.SKILL_ACTIVATED
            if data.action == "activated"
            else AuditAction.SKILL_DEACTIVATED
        )
        self._audit.record(
            event_id=event.id,
            tenant_id=tenant_id,
            actor_id=None,
            action=action,
            outcome=AuditOutcome.SUCCESS,
            resource_type="session",
            resource_id=UUID(event.session_id),
            detail={
                "skill_id": data.skill_id,
                "name": data.name,
                "active_skills": data.active_skills,
            },
        )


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
        audit: AuditSink | None = None,
        tool_calls: RecordToolCall | None = None,
        status: RecordSessionStatus | None = None,
        artifacts: RecordArtifact | None = None,
        artifact_validation: AuthoritativeArtifactValidation | None = None,
        skill_activations: RecordSkillActivation | None = None,
        claim_idle_ms: int | None = None,
        max_deliveries: int | None = None,
        dead_letter_stream: str | None = None,
        registry_key: str | None = None,
        confirmations: ConfirmationRepository | None = None,
    ) -> None:
        self._redis = client or redis.Redis.from_url(
            redis_url or settings.REDIS_URL, decode_responses=True
        )
        self._group = group or settings.EVENT_CONSUMER_GROUP
        self._retry = EventRetryPolicy(
            claim_idle_ms=(
                claim_idle_ms if claim_idle_ms is not None else settings.EVENT_CLAIM_IDLE_MS
            ),
            max_deliveries=(
                max_deliveries if max_deliveries is not None else settings.EVENT_MAX_DELIVERIES
            ),
            dead_letter_stream=(
                dead_letter_stream
                if dead_letter_stream is not None
                else settings.EVENT_DEAD_LETTER_STREAM
            ),
        )
        self._streams = EventStreamRegistry(self._redis, self._group, registry_key)
        self._task_events = TaskEventProjection()
        validation_gate = artifact_validation or AuthoritativeArtifactValidation(
            McpValidationAuthorizer()
        )
        self._projector = SessionEventProjector(
            record=record or RecordAssistantMessage(DjangoSessionRepository()),
            audit=audit or AuditRecorder(DjangoAuditRepository()),
            tool_calls=tool_calls or RecordToolCall(DjangoSessionRepository()),
            status=status or RecordSessionStatus(DjangoSessionRepository()),
            artifacts=artifacts
            or RecordArtifact(
                DjangoArtifactRepository(), DjangoSessionRepository(), validation=validation_gate
            ),
            artifact_validation=validation_gate,
            skill_activations=skill_activations
            or RecordSkillActivation(DjangoSessionRepository()),
            confirmations=confirmations or DjangoConfirmationRepository(),
        )

    @property
    def redis_client(self) -> Any:
        return self._redis

    def handle_event(self, event: SSEEvent, entry_id: str | None = None) -> None:
        if event.type in {
            SSEEventType.OPERATION_STARTED,
            SSEEventType.OPERATION_WAITING,
            SSEEventType.OPERATION_COMPLETED,
            SSEEventType.MEMORY_INDEX_CREATED,
            SSEEventType.MEMORY_INDEX_REVISED,
            SSEEventType.MEMORY_INDEX_SUGGESTED,
            SSEEventType.MEMORY_INDEX_DECIDED,
            SSEEventType.MCP_DECLARATION,
        }:
            self._task_events.handle(event)
            return
        if ActorKind.is_teammate(event.data.get("actor_kind")):
            self._task_events.handle(event)
            if event.type in {
                SSEEventType.MESSAGE_COMPLETED,
                SSEEventType.SESSION_STATUS,
                SSEEventType.RUN_COMPLETED,
                SSEEventType.ERROR,
            }:
                return
        if event.type == SSEEventType.MESSAGE_COMPLETED:
            self._projector.message_completed(event, entry_id)
            return
        if event.type == SSEEventType.SESSION_STATUS:
            self._projector.session_status(event)
            return
        if event.type == SSEEventType.ERROR:
            self._projector.error(event)
            return
        handlers = {
            SSEEventType.REVIEW_DECIDED: self._projector.review_decided,
            SSEEventType.TOOL_CALL_STARTED: self._projector.tool_call_started,
            SSEEventType.TOOL_CALL_COMPLETED: self._projector.tool_call_completed,
            SSEEventType.INTERRUPT_REQUESTED: self._projector.interrupt_requested,
            SSEEventType.INTERRUPT_RESOLVED: self._projector.interrupt_resolved,
            SSEEventType.ARTIFACT_CREATED: self._projector.artifact_created,
            SSEEventType.SKILL_ACTIVATED: self._projector.skill_activation,
            SSEEventType.SKILL_DEACTIVATED: self._projector.skill_activation,
        }
        handler = handlers.get(event.type)
        if handler is not None:
            handler(event)

    def _process(self, response) -> int:
        processed = 0
        for stream, entries in response or []:
            acked: list[str] = []
            for entry_id, fields in entries:
                raw = fields.get("event")
                event_id = ""
                try:
                    if raw is not None:
                        event = SSEEvent.model_validate_json(raw)
                        event_id = event.id
                        self.handle_event(event, fields.get("replay_id") or entry_id)
                    acked.append(entry_id)
                    processed += 1
                except Exception as exc:
                    if self._handle_failure(stream, entry_id, raw, exc, event_id):
                        acked.append(entry_id)
                        processed += 1
            if acked:
                self._redis.xack(stream, self._group, *acked)
        return processed

    def _handle_failure(
        self, stream: str, entry_id: str, raw: str | None, exc: Exception, event_id: str
    ) -> bool:
        """Dead-letter permanent failures and exhausted retries; return True when acked."""
        if self._is_permanent(exc):
            return self._dead_letter(stream, entry_id, raw, exc, event_id, None)
        try:
            deliveries = self._delivery_count(stream, entry_id)
        except Exception:
            logger.exception("failed to read delivery count for event %s", entry_id)
            return False
        if deliveries >= self._retry.max_deliveries:
            return self._dead_letter(stream, entry_id, raw, exc, event_id, deliveries)
        logger.exception("failed to process event %s", entry_id)
        return False

    @staticmethod
    def _is_permanent(exc: Exception) -> bool:
        return isinstance(exc, PERMANENT_ERRORS)

    def _delivery_count(self, stream: str, entry_id: str) -> int:
        entries = self._redis.xpending_range(
            stream, self._group, min=entry_id, max=entry_id, count=1
        )
        if not entries:
            return 1
        return int(entries[0]["times_delivered"])

    def _dead_letter(
        self,
        stream: str,
        entry_id: str,
        raw: str | None,
        exc: Exception,
        event_id: str,
        deliveries: int | None,
    ) -> bool:
        try:
            self._redis.xadd(
                self._retry.dead_letter_stream,
                {
                    "event_id": event_id,
                    "stream": stream,
                    "entry_id": entry_id,
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                    "payload": raw or "",
                    "deliveries": "" if deliveries is None else str(deliveries),
                    "failed_at": datetime.now(UTC).isoformat(),
                },
            )
        except Exception:
            logger.exception("failed to dead-letter event %s", entry_id)
            return False
        logger.warning(
            "dead-lettered event %s from %s (%s): %s: %s",
            entry_id,
            stream,
            event_id or "unknown",
            type(exc).__name__,
            exc,
        )
        return True

    def _reclaim(self, keys: list[str]) -> int:
        processed = 0
        for key in keys:
            try:
                result = self._redis.xautoclaim(
                    key,
                    self._group,
                    CONSUMER_NAME,
                    min_idle_time=self._retry.claim_idle_ms,
                    start_id="0-0",
                    count=50,
                )
            except redis.ResponseError as exc:
                if "NOGROUP" not in str(exc):
                    raise
                self._streams.forget()
                continue
            entries = result[1] if result else []
            processed += self._process([(key, entries)])
        return processed

    def poll_once(self, block_ms: int = 2000) -> int:
        keys = self._streams.discover()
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
            finally:
                close_old_connections()
