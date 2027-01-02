from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from uuid import UUID

from langchain_core.messages import ToolMessage
from pydantic import ValidationError
from sextans.contracts import (
    INTERFACE_TOOL_NAME,
    ActorKind,
    ArtifactValidationState,
    InterfaceDescriptor,
    InterfaceGeneratedData,
    MemoryCardTombstonedData,
    MemoryCardView,
    MemoryCardWrittenData,
    OperationAcceptedData,
    PresentationDecision,
    PresentationRecord,
    ReviewDecision,
    SSEEventType,
    ToolCallCompletedData,
    ToolCallStartedData,
    ToolCallStatus,
)
from sextans.contracts.goals import GOAL_TOOLS

from runtime.app.archive.evidence import EvidenceClassifier
from runtime.app.archive.model import ArchiveUnavailable
from runtime.app.artifacts import ArtifactPublisher
from runtime.app.context import ToolResultRetention
from runtime.app.declarations import McpDeclarationPublisher, ToolResultReader
from runtime.app.execution.emitter import SessionEventEmitter
from runtime.app.execution.model import ToolExecution
from runtime.app.execution.ports import TrajectoryRecorder
from runtime.app.goal_budget import GoalAccount, current_account
from runtime.app.memory import names
from runtime.app.metrics import RuntimeMetrics
from runtime.app.operations import Operation, OperationStore
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.tools import TimedToolInvoker, ToolContext, ToolInvoker

logger = logging.getLogger(__name__)

ToolFn = Callable[[dict[str, Any]], Any]


class ToolMessageBuilder:
    """Builds checkpoint tool messages while archive keeps the complete raw result.

    The stored ``ToolMessage`` keeps the complete result while it fits the
    checkpoint retention caps; prompt construction later makes the truncated
    per-budget copy without touching the stored message.
    """

    def __init__(self, retention: ToolResultRetention) -> None:
        self._retention = retention

    def session_used_chars(self, state: dict[str, Any]) -> int:
        return self._retention.used_chars(state.get("messages", []))

    PRESENTATION_RETRY_HINT = (
        "可根据上述业务理由调整界面内容或来源标注后重新生成；若仍不通过，请改用文字说明结果。"
    )
    PRESENTATION_RETRY_EXHAUSTED_HINT = (
        "本次回复的界面生成已达到重试上限，请直接改用中文文字说明向用户汇报结果，不要再生成界面。"
    )

    def denied(self, decision: dict[str, Any], *, session_used_chars: int = 0) -> ToolMessage:
        is_presentation = (
            decision["tool_name"] == INTERFACE_TOOL_NAME
            and isinstance(decision.get("presentation"), dict)
        )
        retryable = bool(decision.get("presentation_retryable", True)) if is_presentation else False
        payload = {
            "ok": False,
            "decision": "deny",
            "tool": decision["tool_name"],
            "review_result": decision["review_result"],
            "reason": decision["reason"],
            "error": {
                "code": "REVIEW_DENIED",
                "message": decision["reason"],
                "retryable": retryable,
                "details": {
                    "rule": decision["rule"],
                    "review_code": decision.get("code"),
                },
            },
        }
        if decision.get("presentation") is not None:
            payload["presentation"] = decision["presentation"]
        if is_presentation:
            payload["retryable"] = retryable
            payload["retry_hint"] = (
                self.PRESENTATION_RETRY_HINT
                if retryable
                else self.PRESENTATION_RETRY_EXHAUSTED_HINT
            )
        return self.message(decision, payload, session_used_chars=session_used_chars)

    def raw(self, decision: dict[str, Any], payload: Any) -> ToolMessage:
        return ToolMessage(
            content=json.dumps(payload, ensure_ascii=False, default=str),
            tool_call_id=decision["tool_call_id"],
            name=decision["tool_name"],
        )

    def message(
        self,
        decision: dict[str, Any],
        payload: Any,
        declarations: list[dict[str, Any]] | None = None,
        *,
        session_used_chars: int = 0,
        raw_record_id: str | None = None,
    ) -> ToolMessage:
        pinned = None
        if declarations:
            payload = {**payload, "mcp_declarations": declarations}
            pinned = {"mcp_declarations": declarations}
        return ToolMessage(
            content=self._retention.stored_content(
                payload,
                tool=decision["tool_name"],
                session_used_chars=session_used_chars,
                pinned=pinned,
                raw_record_id=raw_record_id,
            ),
            tool_call_id=decision["tool_call_id"],
            name=decision["tool_name"],
        )


class ToolCallRunner:
    """Invokes one reviewed domain tool with timeout, envelope parsing and artifact identity."""

    def __init__(
        self,
        registry: dict[str, ToolFn],
        artifacts: ArtifactPublisher,
        tool_timeout_seconds: float,
    ) -> None:
        self._registry = registry
        self._artifacts = artifacts
        self._tool_timeout_seconds = tool_timeout_seconds

    def timeout_for(self, fn: ToolFn) -> float:
        if isinstance(fn, TimedToolInvoker):
            return fn.timeout_seconds
        return self._tool_timeout_seconds

    async def run(self, state: dict[str, Any], decision: dict[str, Any]) -> ToolExecution:
        started = time.monotonic()
        attempts: tuple[dict[str, Any], ...] = ()
        status = ToolCallStatus.SUCCESS
        error: dict[str, Any] | None = None
        timeout_seconds = self._tool_timeout_seconds
        try:
            name = decision["tool_name"]
            goal = state.get("goal")
            fn = self._registry.get(name)
            if name == "get_goal":
                return ToolExecution(
                    status=ToolCallStatus.SUCCESS,
                    payload={"ok": True, "goal": decision.get("current_goal", goal)},
                    error=None, duration_ms=0,
                )
            if name in GOAL_TOOLS and (
                not goal or goal["status"] != "running" or state.get("actor_id") != "main"
                or not ActorKind.is_main_assistant(state.get("actor_kind"))
            ):
                raise PermissionError("only active main goal runs may report")

            if fn is None:
                raise LookupError(f"tool not registered: {decision['tool_name']}")
            timeout_seconds = self.timeout_for(fn)
            if isinstance(fn, ToolInvoker):
                context = ToolContext(
                    goal=goal if name in GOAL_TOOLS else None,
                    run_id=state.get("run_id"),
                    tenant_id=str(state.get("tenant_id", "")),
                    user_id=str(state.get("user_id", "")),
                    session_id=str(state.get("session_id", "")),
                    request_id=str(state.get("request_id", "")),
                    tool_call_id=decision["tool_call_id"],
                    role=state.get("role") or None,
                    actor_kind=str(state.get("actor_kind", "main_assistant")),
                    actor_id=str(state.get("actor_id", "main")),
                    allowed_tools=(
                        tuple(state.get("allowed_tools") or state.get("available_tools") or [])
                        if state.get("allowed_tools") is not None
                        or state.get("available_tools") is not None
                        else None
                    ),
                    teammate_id=(
                        str(state.get("actor_id", "")).removeprefix("teammate:")
                        if ActorKind.is_teammate(state.get("actor_kind"))
                        else None
                    ),
                    execution_id=(
                        str(state["execution_id"])
                        if state.get("execution_id")
                        else None
                    ),
                )
                observed_invoke = getattr(fn, "invoke_observed", None)
                if observed_invoke is None:
                    payload = await asyncio.wait_for(
                        fn.invoke(decision["args"], context),
                        timeout=timeout_seconds,
                    )
                else:
                    observed = await asyncio.wait_for(
                        observed_invoke(decision["args"], context),
                        timeout=timeout_seconds,
                    )
                    payload = observed.payload
                    attempts = observed.attempts
            else:
                payload = fn(decision["args"])
                if inspect.isawaitable(payload):
                    payload = await asyncio.wait_for(payload, timeout=timeout_seconds)
            if isinstance(payload, dict) and payload.get("ok") is False:
                error = payload.get("error")
                status = (
                    ToolCallStatus.TIMEOUT
                    if isinstance(error, dict) and error.get("code") == "TIMEOUT"
                    else ToolCallStatus.ERROR
                )
            if (
                status == ToolCallStatus.SUCCESS
                and decision.get("presentation") is not None
                and isinstance(payload, dict)
            ):
                payload = {**payload, "presentation": decision["presentation"]}
        except TimeoutError:
            status = ToolCallStatus.TIMEOUT
            error = {
                "code": "TIMEOUT",
                "message": "该服务响应超时",
                "retryable": True,
                "details": {
                    "tool": decision["tool_name"],
                    "timeout_seconds": timeout_seconds,
                },
            }
            payload = {"ok": False, "error": error}
        except Exception:
            logger.exception(
                "tool %s failed in session %s",
                decision["tool_name"],
                state.get("session_id", ""),
                extra={
                    "tool_name": decision["tool_name"],
                    "tool_call_id": decision["tool_call_id"],
                    "session_id": str(state.get("session_id", "")),
                    "tenant_id": str(state.get("tenant_id", "")),
                    "request_id": str(state.get("request_id", "")),
                },
            )
            status = ToolCallStatus.ERROR
            error = {
                "code": "UPSTREAM_UNAVAILABLE",
                "message": "该服务暂不可用",
                "retryable": True,
                "details": {"tool": decision["tool_name"]},
            }
            payload = {"ok": False, "error": error}
        envelope = None
        transport_payload = None
        if status == ToolCallStatus.SUCCESS:
            try:
                envelope = ToolResultReader.read(payload)
            except ValueError:
                status = ToolCallStatus.ERROR
                error = {
                    "code": "INVALID_DECLARATION",
                    "message": "工具声明格式无效",
                    "retryable": False,
                }
                payload = {"ok": False, "error": error}
            if envelope is not None:
                transport_payload = payload
                payload = envelope.data
        published_artifact_id: str | None = None
        artifact_event = None
        if status == ToolCallStatus.SUCCESS and isinstance(payload, dict):
            published = self._artifacts.publish(
                payload,
                tenant_id=str(state.get("tenant_id", "")),
                tool_call_id=decision["tool_call_id"],
                previous_artifacts=state.get("artifacts", []),
            )
            payload = published.payload
            if published.event is not None:
                published_artifact_id = published.event.artifact_id
                artifact_event = published.event
        elapsed = time.monotonic() - started
        RuntimeMetrics.record_tool_call(
            tool=decision["tool_name"], status=status.value, duration_seconds=elapsed
        )
        return ToolExecution(
            status=status,
            payload=payload,
            error=error,
            duration_ms=int(elapsed * 1000),
            artifact_id=published_artifact_id,
            artifact_event=artifact_event,
            attempts=attempts,
            envelope=envelope,
            transport_payload=transport_payload,
        )


class ToolCallJournal:
    """Fail-closed archive barrier for tool intents, denials and results."""

    def __init__(self, trajectory: TrajectoryRecorder, messages: ToolMessageBuilder) -> None:
        self._trajectory = trajectory
        self._messages = messages

    async def record_denied(
        self,
        state: dict[str, Any],
        decision: dict[str, Any],
        *,
        session_used_chars: int = 0,
    ) -> ToolMessage:
        denied = self._messages.denied(decision, session_used_chars=session_used_chars)
        archived = await self._trajectory.append(
            state,
            "tool.result",
            {
                "tool_call_id": decision["tool_call_id"],
                "tool_name": decision["tool_name"],
                "input": decision["args"],
                "status": "denied",
                "decision": decision,
                "message": denied.model_dump(mode="json"),
            },
            correlation_id=decision["tool_call_id"],
        )
        if archived is None:
            raise ArchiveUnavailable("denied tool archive barrier is not configured")
        self._trajectory.bind_message(state, denied, archived.record_id)
        return denied

    async def record_intent(self, state: dict[str, Any], decision: dict[str, Any]) -> UUID:
        archived_intent = await self._trajectory.append(
            state,
            "tool.call",
            {
                "tool_call_id": decision["tool_call_id"],
                "tool_name": decision["tool_name"],
                "input": decision["args"],
                "review": decision,
            },
            correlation_id=decision["tool_call_id"],
        )
        if archived_intent is None:
            raise ArchiveUnavailable("tool call archive barrier is not configured")
        return archived_intent.record_id

    async def record_skill_result(
        self,
        state: dict[str, Any],
        decision: dict[str, Any],
        payload: Any,
        raw_message: ToolMessage,
        intent_id: UUID,
    ) -> UUID:
        archived = await self._trajectory.append(
            state,
            "tool.result",
            {
                "tool_call_id": decision["tool_call_id"],
                "tool_name": decision["tool_name"],
                "input": decision["args"],
                "output": payload,
                "status": "success",
                "message": raw_message.model_dump(mode="json"),
            },
            correlation_id=decision["tool_call_id"],
            references=[intent_id],
        )
        if archived is None:
            raise ArchiveUnavailable("tool result archive barrier is not configured")
        self._trajectory.bind_message(state, raw_message, archived.record_id)
        return archived.record_id

    async def record_result(
        self,
        state: dict[str, Any],
        decision: dict[str, Any],
        execution: ToolExecution,
        intent_id: UUID,
    ) -> Any:
        archived = await self._trajectory.append(
            state,
            "tool.result",
            {
                "tool_call_id": decision["tool_call_id"],
                "tool_name": decision["tool_name"],
                "input": decision["args"],
                "output": execution.transport_payload or execution.payload,
                "status": execution.status.value,
                "error": execution.error,
                "duration_ms": execution.duration_ms,
                "attempts": execution.attempts,
                "artifact_identity": execution.artifact_id,
                "deterministic_evidence": EvidenceClassifier().capture(decision, execution.payload),
                "message": self._messages.raw(decision, execution.payload).model_dump(mode="json"),
            },
            correlation_id=decision["tool_call_id"],
            references=[intent_id],
        )
        if archived is None:
            raise ArchiveUnavailable("tool result archive barrier is not configured")
        self._trajectory.bind_message(
            state,
            self._messages.raw(decision, execution.transport_payload or execution.payload),
            archived.record_id,
        )
        return archived


class OperationLedger:
    """Owns tool operation identity, adoption, terminal recovery and outcome persistence."""

    def __init__(self, operations: OperationStore) -> None:
        self._operations = operations

    @staticmethod
    def identity(state: dict[str, Any]) -> tuple[str, str, str]:
        actor_id = str(state.get("actor_id", "main"))
        work_id = str(state.get("work_id") or state.get("team_task_id") or "")
        return actor_id, work_id, str(state["session_id"])

    async def start(
        self, state: dict[str, Any], decisions: list[dict[str, Any]]
    ) -> dict[str, Operation]:
        started: dict[str, Operation] = {}
        actor_id, work_id, session_id = self.identity(state)
        for decision in decisions:
            tool_call_id = decision["tool_call_id"]
            operation = Operation(
                operation_id=f"tool:{session_id}:{actor_id}:{work_id}:{tool_call_id}",
                session_id=UUID(session_id),
                tool_call_id=tool_call_id,
                tool_name=decision["tool_name"],
                correlation_id=tool_call_id,
                idempotency_key=f"{session_id}:{actor_id}:{work_id}:{tool_call_id}",
                status="pending",
                run_id=str(state.get("run_id", "")),
                actor_kind=str(state.get("actor_kind", "main_assistant")),
                actor_id=actor_id,
                work_id=work_id,
            )
            existing = await self._operations.start(operation)
            if existing.tool_name != decision["tool_name"]:
                raise ArchiveUnavailable("tool call identity belongs to a different operation")
            if existing.status == "pending":
                await self._operations.complete(
                    replace(
                        existing,
                        status="indeterminate",
                        error=existing.unknown_outcome_error(),
                    ),
                    f"attempt:{operation.operation_id}",
                )
            started[tool_call_id] = existing
        return started

    async def record_outcome(self, operation: Operation, execution: ToolExecution) -> ToolExecution:
        if execution.accepts_operation:
            return execution
        payload = execution.payload
        status = "completed" if execution.status == ToolCallStatus.SUCCESS else "failed"
        saved = replace(
            operation,
            status=status,
            output=(
                {
                    **payload,
                    "operation_id": payload.get("operation_id") or operation.operation_id,
                    "idempotency_key": operation.idempotency_key,
                }
                if isinstance(payload, dict)
                else {"ok": True, "content": payload}
            ),
            error=execution.error,
        )
        try:
            await self._operations.complete(saved, f"result:{operation.operation_id}")
        except Exception as exc:
            raise ArchiveUnavailable("tool outcome persistence failed") from exc
        return execution

    async def _mark_indeterminate(self, operation: Operation) -> Operation:
        updated = replace(
            operation,
            status="indeterminate",
            output=None,
            error=operation.unknown_outcome_error(),
        )
        try:
            await self._operations.complete(
                updated, f"recovery:{operation.operation_id}:indeterminate"
            )
        except Exception as exc:
            raise ArchiveUnavailable("operation recovery persistence failed") from exc
        stored = await self._operations.get_async(operation.operation_id)
        return stored if stored is not None else updated

    async def recover_terminal_results(
        self, state: dict[str, Any], decisions: list[dict[str, Any]]
    ) -> dict[str, ToolExecution]:
        actor_id, work_id, session_id = self.identity(state)
        recovered: dict[str, ToolExecution] = {}
        for decision in decisions:
            operation = await self._operations.get_by_tool_call_async(
                decision["tool_call_id"],
                session_id=session_id,
                actor_id=actor_id,
                work_id=work_id,
            )
            if (
                operation is None
                or (not operation.terminal and operation.status != "pending")
                or operation.tool_name != decision["tool_name"]
            ):
                continue
            internal_id = f"tool:{session_id}:{actor_id}:{work_id}:{decision['tool_call_id']}"
            if operation.status == "pending" and operation.operation_id == internal_id:
                # A pending placeholder for an internal tool call can only mean the
                # runtime died before recording whether the side effect began.
                operation = await self._mark_indeterminate(operation)
            if operation.status == "pending":
                recovered[decision["tool_call_id"]] = ToolExecution(
                    status=ToolCallStatus.SUCCESS,
                    payload={
                        "ok": True,
                        "pending": True,
                        "operation_id": operation.operation_id,
                        "correlation_id": operation.correlation_id,
                        "idempotency_key": operation.idempotency_key,
                    },
                    error=None,
                    duration_ms=0,
                )
                continue
            if operation.status == "indeterminate":
                error = operation.unknown_outcome_error()
                if operation.error != error:
                    operation = await self._mark_indeterminate(operation)
                    error = operation.unknown_outcome_error()
                recovered[decision["tool_call_id"]] = ToolExecution(
                    status=ToolCallStatus.ERROR,
                    payload={"ok": False, "error": error},
                    error=error,
                    duration_ms=0,
                )
                continue
            status = (
                ToolCallStatus.SUCCESS if operation.status == "completed" else ToolCallStatus.ERROR
            )
            transport = operation.output or {"ok": False, "error": operation.error}
            envelope = (
                ToolResultReader.read(transport) if status == ToolCallStatus.SUCCESS else None
            )
            recovered[decision["tool_call_id"]] = ToolExecution(
                status=status,
                payload=envelope.data if envelope is not None else transport,
                error=operation.error,
                duration_ms=0,
                envelope=envelope,
                transport_payload=transport if envelope is not None else None,
            )
        return recovered

    async def accept(
        self, state: dict[str, Any], decision: dict[str, Any], payload: dict[str, Any]
    ) -> Operation:
        actor_id, work_id, session_id = self.identity(state)
        previous = await self._operations.get_by_tool_call_async(
            decision["tool_call_id"],
            session_id=session_id,
            actor_id=actor_id,
            work_id=work_id,
        )
        operation = Operation(
            operation_id=payload["operation_id"],
            session_id=UUID(session_id),
            tool_call_id=decision["tool_call_id"],
            tool_name=decision["tool_name"],
            correlation_id=str(payload.get("correlation_id") or decision["tool_call_id"]),
            idempotency_key=str(payload.get("idempotency_key") or decision["tool_call_id"]),
            status="pending",
            run_id=str(state.get("run_id", "")),
            actor_kind=str(state.get("actor_kind", "main_assistant")),
            actor_id=actor_id,
            work_id=work_id,
        )
        if (
            previous is not None
            and previous.operation_id != operation.operation_id
            and previous.status in {"pending", "indeterminate"}
        ):
            operation = await self._operations.adopt_pending(
                operation, previous_id=previous.operation_id
            )
        else:
            if previous is not None and previous.operation_id != operation.operation_id:
                await self._operations.retire(previous.operation_id)
            operation = await self._operations.start(operation)
        return operation


class MemoryCardEventPublisher:
    """Publishes memory card mutation events from completed memory tool results."""

    EVENT_TYPES = {
        names.MEMORY_WRITE: SSEEventType.MEMORY_CARD_WRITTEN,
        names.MEMORY_FORGET: SSEEventType.MEMORY_CARD_TOMBSTONED,
    }

    def __init__(self, emitter: SessionEventEmitter) -> None:
        self._emitter = emitter

    async def emit(
        self,
        state: dict[str, Any],
        decision: dict[str, Any],
        execution: ToolExecution,
    ) -> None:
        event_type = self.EVENT_TYPES.get(decision["tool_name"])
        if event_type is None or execution.status is not ToolCallStatus.SUCCESS:
            return
        payload = execution.payload
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return
        if not payload.get("events"):
            return
        raw_card = payload.get("card")
        if not isinstance(raw_card, dict):
            return
        tenant_id = str(state.get("tenant_id", ""))
        try:
            card = MemoryCardView.model_validate(
                {
                    **raw_card,
                    "tenant_id": tenant_id,
                    "session_id": str(state.get("session_id", "")),
                }
            )
        except ValidationError:
            logger.warning(
                "skipping memory card event for malformed card payload",
                extra={
                    "tool_call_id": decision["tool_call_id"],
                    "session_id": str(state.get("session_id", "")),
                },
            )
            return
        if event_type is SSEEventType.MEMORY_CARD_WRITTEN:
            data = MemoryCardWrittenData(
                tenant_id=tenant_id,
                card=card,
                superseded_card_id=payload.get("superseded_card_id"),
            )
        else:
            data = MemoryCardTombstonedData(
                tenant_id=tenant_id,
                card=card,
                forgotten_card_id=payload.get("forgotten_card_id"),
            )
        await self._emitter.emit(state, event_type, data.model_dump(mode="json"))


class ToolCompletionReporter:
    """Emits tool lifecycle, declaration and memory events after durable capture."""

    def __init__(
        self,
        emitter: SessionEventEmitter,
        declarations: McpDeclarationPublisher,
    ) -> None:
        self._emitter = emitter
        self._declarations = declarations
        self._memory_cards = MemoryCardEventPublisher(emitter)

    async def emit_skill_outcome(self, state: dict[str, Any], outcome: Any) -> None:
        if outcome.event is None or outcome.event_type is None:
            return
        event_data = outcome.event.model_dump(mode="json")
        event_data["tenant_id"] = str(state.get("tenant_id", ""))
        await self._emitter.emit(state, outcome.event_type, event_data)

    async def emit_tool_started(self, state: dict[str, Any], decision: dict[str, Any]) -> None:
        await self._emitter.emit(
            state,
            SSEEventType.TOOL_CALL_STARTED,
            ToolCallStartedData(
                tenant_id=str(state.get("tenant_id", "")),
                tool_call_id=decision["tool_call_id"],
                tool_name=decision["tool_name"],
                mcp_server=decision["mcp_server"],
                input=decision["args"],
                review_result=ReviewDecision(decision["review_result"]),
            ).model_dump(mode="json"),
        )

    async def emit_operation_started(self, state: dict[str, Any], operation: Operation) -> None:
        await self._emitter.emit(
            state,
            SSEEventType.OPERATION_STARTED,
            OperationAcceptedData(
                run_id=str(state.get("run_id", "")),
                tenant_id=str(state.get("tenant_id", "")),
                operation_id=operation.operation_id,
                tool_call_id=operation.tool_call_id,
                tool_name=operation.tool_name,
                correlation_id=operation.correlation_id,
            ).model_dump(mode="json"),
        )

    async def publish_completion(
        self,
        state: dict[str, Any],
        decision: dict[str, Any],
        execution: ToolExecution,
        raw_result_id: UUID,
        raw_intent_id: UUID,
    ) -> list[dict[str, Any]]:
        declarations = await self._declarations.publish(
            state,
            decision,
            execution.envelope,
            raw_result_id,
            raw_intent_id,
        )
        await self._emit_tool_completed(state, decision, execution)
        return declarations

    async def _emit_tool_completed(
        self, state: dict[str, Any], decision: dict[str, Any], execution: ToolExecution
    ) -> None:
        await self._emitter.emit(
            state,
            SSEEventType.TOOL_CALL_COMPLETED,
            ToolCallCompletedData(
                tenant_id=str(state.get("tenant_id", "")),
                tool_call_id=decision["tool_call_id"],
                tool_name=decision["tool_name"],
                status=execution.status,
                output=execution.payload,
                error=execution.error,
                duration_ms=execution.duration_ms,
                review_result=ReviewDecision(decision["review_result"]),
            ).model_dump(mode="json"),
        )
        await self._memory_cards.emit(state, decision, execution)
        if (
            decision["tool_name"] == names.MEMORY_WRITE
            and execution.status == ToolCallStatus.SUCCESS
        ):
            await self._declarations.accepted(state, decision)
        if (
            decision["tool_name"] == INTERFACE_TOOL_NAME
            and execution.status == ToolCallStatus.SUCCESS
            and isinstance(execution.payload, dict)
            and execution.payload.get("ok") is True
        ):
            await self._emit_interface_generated(state, decision, execution.payload)
        if execution.artifact_event is not None:
            await self._emitter.emit(
                state,
                SSEEventType.ARTIFACT_CREATED,
                execution.artifact_event.model_dump(mode="json"),
            )

    async def _emit_interface_generated(
        self, state: dict[str, Any], decision: dict[str, Any], payload: dict[str, Any]
    ) -> None:
        """Emits interface.generated only after the tool call fully completed and was archived."""
        try:
            descriptor = InterfaceDescriptor.model_validate(payload.get("descriptor"))
            presentation = PresentationRecord.model_validate(payload.get("presentation"))
        except ValidationError:
            logger.warning(
                "skipping interface.generated for malformed payload",
                extra={
                    "tool_call_id": decision["tool_call_id"],
                    "session_id": str(state.get("session_id", "")),
                },
            )
            return
        if presentation.decision is PresentationDecision.DENY:
            return
        data = InterfaceGeneratedData(
            tenant_id=str(state.get("tenant_id", "")),
            interface_id=str(payload.get("interface_id") or decision["tool_call_id"]),
            tool_call_id=str(decision["tool_call_id"]),
            descriptor=descriptor,
            decision=presentation.decision,
            reason=presentation.reason,
            rule=presentation.rule,
            code=presentation.code,
            rule_tier=presentation.rule_tier,
            rules_version=presentation.rules_version,
            rules_source=presentation.rules_source,
            source_tool_call_ids=list(presentation.source_tool_call_ids),
            source=presentation.source,
            classifier=presentation.classifier,
        )
        await self._emitter.emit(
            state, SSEEventType.INTERFACE_GENERATED, data.model_dump(mode="json")
        )


class ToolExecutionCoordinator:
    """Executes reviewed tool calls through archive, operation and declaration boundaries."""

    def __init__(
        self,
        skill_tools: SkillActivationCommands,
        runner: ToolCallRunner,
        journal: ToolCallJournal,
        ledger: OperationLedger,
        reporter: ToolCompletionReporter,
        messages: ToolMessageBuilder,
    ) -> None:
        self._skill_tools = skill_tools
        self._runner = runner
        self._journal = journal
        self._ledger = ledger
        self._reporter = reporter
        self._messages = messages

    async def execute(self, state: dict[str, Any]) -> dict[str, Any]:
        decisions = (state.get("pending_review") or {}).get("decisions", [])
        state = dict(state)
        recovered = await self._ledger.recover_terminal_results(state, decisions)
        session_used = self._messages.session_used_chars(state)
        results: list[ToolMessage | None] = [None] * len(decisions)
        intents: dict[str, UUID] = {}
        active_skills = list(state.get("active_skills", []))
        artifacts = list(state.get("artifacts", []))
        pending: list[tuple[int, dict[str, Any]]] = []
        waits: list[dict[str, Any]] = []
        available_tools = state.get("available_tools")
        for index, decision in enumerate(decisions):
            if decision["decision"] != ReviewDecision.ALLOW.value:
                denied = await self._journal.record_denied(
                    state, decision, session_used_chars=session_used
                )
                results[index] = denied
                session_used += len(denied.content)
                continue
            snapshot = await GoalAccount.refresh(state.get("goal"))
            if decision["tool_name"] == "get_goal":
                decision = {**decision, "current_goal": snapshot}
            intent_id = await self._journal.record_intent(state, decision)
            intents[decision["tool_call_id"]] = intent_id
            if decision["tool_call_id"] in recovered:
                execution = recovered[decision["tool_call_id"]]
                if execution.accepts_operation:
                    operation = await self._ledger.accept(state, decision, execution.payload)
                    await self._reporter.emit_operation_started(state, operation)
                    if not operation.terminal:
                        waits.append(
                            {
                                "operation_id": operation.operation_id,
                                "tool_call_id": operation.tool_call_id,
                                "tool_name": operation.tool_name,
                                "correlation_id": operation.correlation_id,
                            }
                        )
                        await self._journal.record_result(state, decision, execution, intent_id)
                        continue
                archived_result = await self._journal.record_result(
                    state, decision, execution, intent_id
                )
                declarations = await self._reporter.publish_completion(
                    state, decision, execution, archived_result.record_id, intent_id
                )
                results[index] = self._messages.message(
                    decision,
                    execution.payload,
                    declarations,
                    session_used_chars=session_used,
                    raw_record_id=str(archived_result.record_id),
                )
                session_used += len(results[index].content)
                continue
            if self._skill_tools.handles(decision["tool_name"]):
                outcome = self._skill_tools.execute(
                    decision["tool_name"], decision["args"], active_skills
                )
                active_skills = outcome.active_skills
                if outcome.available_tools is not None:
                    available_tools = sorted({*(available_tools or []), *outcome.available_tools})
                await self._reporter.emit_skill_outcome(state, outcome)
                raw_message = self._messages.raw(decision, outcome.payload)
                recorded_id = await self._journal.record_skill_result(
                    state, decision, outcome.payload, raw_message, intent_id
                )
                skill_result = self._messages.message(
                    decision,
                    outcome.payload,
                    session_used_chars=session_used,
                    raw_record_id=str(recorded_id),
                )
                results[index] = skill_result
                session_used += len(skill_result.content)
                continue
            await self._reporter.emit_tool_started(state, decision)
            pending.append((index, decision))
        started = await self._ledger.start(state, [decision for _, decision in pending])
        if pending:
            executions = await asyncio.gather(
                *(self._runner.run(state, decision) for _index, decision in pending)
            )
            for (index, decision), execution in zip(pending, executions, strict=True):
                accepted = execution.accepts_operation
                execution = await self._ledger.record_outcome(
                    started[decision["tool_call_id"]], execution
                )
                if accepted:
                    operation = await self._ledger.accept(state, decision, execution.payload)
                    await self._reporter.emit_operation_started(state, operation)
                    if not operation.terminal:
                        waits.append(
                            {
                                "operation_id": operation.operation_id,
                                "tool_call_id": operation.tool_call_id,
                                "tool_name": operation.tool_name,
                                "correlation_id": operation.correlation_id,
                            }
                        )
                        await self._journal.record_result(
                            state, decision, execution, intents[decision["tool_call_id"]]
                        )
                        continue
                    execution = ToolExecution(
                        status=(
                            ToolCallStatus.SUCCESS
                            if operation.status == "completed"
                            else ToolCallStatus.ERROR
                        ),
                        payload=operation.output or {"ok": False, "error": operation.error},
                        error=operation.error,
                        duration_ms=execution.duration_ms,
                    )
                archived_result = await self._journal.record_result(
                    state, decision, execution, intents[decision["tool_call_id"]]
                )
                declarations = await self._reporter.publish_completion(
                    state,
                    decision,
                    execution,
                    archived_result.record_id,
                    intents[decision["tool_call_id"]],
                )
                results[index] = self._messages.message(
                    decision,
                    execution.payload,
                    declarations,
                    session_used_chars=session_used,
                    raw_record_id=str(archived_result.record_id),
                )
                session_used += len(results[index].content)
                if (
                    execution.artifact_id is not None
                    and execution.artifact_event is not None
                    and execution.artifact_event.validation_state
                    in {ArtifactValidationState.VERIFIED, ArtifactValidationState.UNVERIFIED}
                ):
                    # Failed and indeterminate explorations remain visible, but are
                    # not candidates available to downstream verified work.
                    artifacts.append(execution.artifact_id)
                if (
                    decision["tool_name"] in {"complete_goal", "block_goal"}
                    and execution.status == ToolCallStatus.SUCCESS
                    and execution.payload.get("ok")
                    and state.get("goal")
                ):
                    if account := current_account.get():
                        account.finished = True
                    state["goal"] = (
                        None if decision["tool_name"] == "complete_goal"
                        else {**state["goal"], "status": "blocked"}
                    )
        return {
            "goal": state.get("goal"),
            "messages": [message for message in results if message is not None],
            "pending_review": None,
            "active_skills": active_skills,
            "available_tools": available_tools,
            "artifacts": artifacts,
            "pending_waits": waits,
        }
