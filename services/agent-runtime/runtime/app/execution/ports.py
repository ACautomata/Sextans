from __future__ import annotations

from typing import Any, Protocol
from uuid import UUID

from sextans.contracts import SSEEventType, ToolResultEnvelope


class EventEmitter(Protocol):
    async def emit(
        self, state: dict[str, Any], event_type: SSEEventType, data: dict[str, Any]
    ) -> None: ...


class TrajectoryRecorder(Protocol):
    async def append(
        self,
        state: dict[str, Any],
        kind: str,
        payload: dict[str, Any],
        *,
        correlation_id: str | None = None,
        references: list[UUID] | tuple[UUID, ...] = (),
        record_id: UUID | None = None,
    ) -> Any | None: ...

    async def ensure_messages(self, state: dict[str, Any]) -> None: ...

    def bind_message(self, state: dict[str, Any], message: Any, record_id: UUID) -> None: ...

    def reference_for_message(self, state: dict[str, Any], message: Any) -> UUID | None: ...


class OverflowDetector(Protocol):
    """Domain policy deciding whether a provider failure is a context overflow."""

    def is_context_overflow(self, exc: BaseException) -> bool: ...


class ContextUsageReporter(Protocol):
    """Reports one pre-model-call 上下文用量 estimate; failures must not block calls."""

    async def report(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str,
        request_id: str,
        actor_kind: str,
        actor_id: str,
        tokens: int,
        input_budget_tokens: int,
    ) -> None: ...


class DeclarationPublisher(Protocol):
    async def publish(
        self,
        state: dict[str, Any],
        decision: dict[str, Any],
        envelope: ToolResultEnvelope | None,
        raw_result_id: UUID,
        raw_intent_id: UUID,
    ) -> list[dict[str, Any]]: ...

    async def accepted(self, state: dict[str, Any], decision: dict[str, Any]) -> None: ...
