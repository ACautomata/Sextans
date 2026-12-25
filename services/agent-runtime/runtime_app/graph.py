from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Annotated, Any, TypedDict
from uuid import UUID

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AnyMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt
from sextans_contracts import (
    ArtifactCreatedData,
    ArtifactValidationState,
    InterruptAction,
    InterruptResolvedData,
    OperationAcceptedData,
    ReviewDecision,
    ReviewDecisionData,
    ReviewMode,
    SSEEventType,
    ToolCallCompletedData,
    ToolCallStartedData,
    ToolCallStatus,
    ToolResultEnvelope,
)

from runtime_app.archive.capture import ArchiveCapture
from runtime_app.archive.evidence import DeterministicEvidence
from runtime_app.archive.model import ArchiveUnavailable
from runtime_app.archive.repository import ArchiveRecorder
from runtime_app.artifacts import ArtifactPublisher
from runtime_app.context import ContextBudget, ContextWindow
from runtime_app.declarations import (
    McpDeclarationPublisher,
    SuggestionDecisionTool,
    ToolResultReader,
)
from runtime_app.events import EventWriter, NullEventWriter
from runtime_app.gate.model import GateReviewItem, PendingGate
from runtime_app.memory import MemoryEventTranslator
from runtime_app.metrics import RuntimeMetrics
from runtime_app.operations import (
    NullOperationStore,
    Operation,
    OperationStore,
    OperationStoreGateway,
)
from runtime_app.review.model import ReviewContext, ReviewRequest
from runtime_app.review.policy import ReviewPolicy
from runtime_app.review.rules import DeterministicReviewRules
from runtime_app.skills.activation import SkillActivationTools
from runtime_app.skills.catalog import ToolCatalog
from runtime_app.skills.prompt import AgentPromptBuilder
from runtime_app.skills.registry import SkillRegistry
from runtime_app.tools import TimedToolInvoker, ToolContext, ToolInvoker

logger = logging.getLogger(__name__)


class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    session_id: str
    stage: str | None
    session_kind: str
    tenant_id: str
    user_id: str
    available_skills: list[str]
    active_skills: list[str]
    artifacts: list[str]
    review_mode: str
    pending_review: dict[str, Any] | None
    pending_gate: dict[str, Any] | None
    tool_call_times: list[str]
    request_id: str
    run_id: str
    role: str
    handoff_context: dict[str, Any] | None
    pending_waits: list[dict[str, Any]]
    actor_kind: str
    actor_id: str
    allowed_tools: list[str] | None
    context_refs: list[str]
    max_tool_calls: int
    available_tools: list[str] | None
    team_task_id: str | None
    work_id: str
    delivered_input_ids: list[str]


ToolFn = Callable[[dict[str, Any]], Any]


@dataclass(frozen=True)
class ToolExecution:
    """Outcome of one tool invocation, emitted after concurrent execution completes."""

    status: ToolCallStatus
    payload: Any
    error: dict[str, Any] | None
    duration_ms: int
    artifact_id: str | None = None
    artifact_event: ArtifactCreatedData | None = None
    attempts: tuple[dict[str, Any], ...] = ()
    envelope: ToolResultEnvelope | None = None
    transport_payload: dict[str, Any] | None = None


class SessionEventEmitter:
    """Publishes graph events to the session named in graph state."""

    def __init__(self, events: EventWriter) -> None:
        self._events = events

    async def emit(self, state: AgentState, event_type: SSEEventType, data: dict[str, Any]) -> None:
        session_id = state.get("session_id")
        if not session_id:
            return
        data = dict(data)
        data.setdefault("actor_kind", state.get("actor_kind", "main_assistant"))
        data.setdefault("actor_id", state.get("actor_id", "main"))
        await self._events.emit(UUID(str(session_id)), event_type, data)


class PromptComposer:
    """Builds the prompt, tool schemas and bounded context window for one model call."""

    def __init__(
        self,
        skills: SkillRegistry,
        catalog: ToolCatalog,
        skill_tools: SkillActivationTools,
        context_budget: ContextBudget,
    ) -> None:
        self._prompt = AgentPromptBuilder(skills)
        self._catalog = catalog
        self._skill_tools = skill_tools
        self._context = context_budget

    def tool_schemas(self) -> list[dict[str, Any]]:
        return [*self._catalog.tool_schemas(), *self._skill_tools.tool_schemas()]

    def schemas_for(self, state: AgentState) -> list[dict[str, Any]]:
        allowed = state.get("allowed_tools")
        schemas = self.tool_schemas()
        if allowed is None:
            return schemas
        permitted = {*allowed, "suggest_teammate"}
        return [schema for schema in schemas if schema["name"] in permitted]

    def window_for(self, state: AgentState, schemas: list[dict[str, Any]]) -> ContextWindow:
        extra_tokens = self._context.estimate_text(
            json.dumps(schemas, ensure_ascii=False, default=str)
        )
        window = self._context.fit(
            self._prompt.build(state), state["messages"], extra_tokens=extra_tokens
        )
        if window.dropped_messages or window.truncated_messages:
            session_id = str(state.get("session_id", ""))
            logger.info(
                "context window trimmed conversation history for session %s",
                session_id,
                extra={
                    "session_id": session_id,
                    "dropped_messages": window.dropped_messages,
                    "truncated_messages": window.truncated_messages,
                },
            )
        return window

    def truncate_tool_output(
        self, payload: Any, *, tool: str, pinned: dict[str, Any] | None = None
    ) -> str:
        return self._context.truncate_tool_output(payload, tool=tool, pinned=pinned)


class ReviewCoordinator:
    """Reviews model tool calls and resolves human approval gates for one turn."""

    def __init__(
        self,
        policy: ReviewPolicy,
        catalog: ToolCatalog,
        skill_tools: SkillActivationTools,
        emitter: SessionEventEmitter,
        archive: ArchiveCapture,
    ) -> None:
        self._policy = policy
        self._catalog = catalog
        self._skill_tools = skill_tools
        self._emitter = emitter
        self._archive = archive

    def _review_context(self, state: AgentState, now: datetime) -> ReviewContext:
        recent = tuple(datetime.fromisoformat(stamp) for stamp in state.get("tool_call_times", []))
        return ReviewContext(
            tenant_id=str(state.get("tenant_id", "")),
            user_id=str(state.get("user_id", "")),
            session_id=str(state.get("session_id", "")),
            active_skills=tuple(state.get("active_skills", [])),
            allowed_tools=(
                tuple(state["allowed_tools"]) if state.get("allowed_tools") is not None else None
            ),
            actor_kind=str(state.get("actor_kind", "main_assistant")),
            review_mode=state.get("review_mode", ReviewMode.AUTO.value),
            recent_call_times=recent,
            now=now,
            max_calls_per_window=self._policy.max_calls_per_window,
            window_seconds=self._policy.window_seconds,
            max_tool_calls=(
                state.get("max_tool_calls") if state.get("actor_kind") == "teammate" else None
            ),
        )

    async def auto_review(self, state: AgentState) -> dict[str, Any]:
        last = state["messages"][-1]
        calls = getattr(last, "tool_calls", None) or []
        now = datetime.now(UTC)
        context = self._review_context(state, now)
        decisions: list[dict[str, Any]] = []
        reviewed_calls = 0
        for call in calls:
            request = ReviewRequest(
                tool_call_id=str(call.get("id") or ""),
                tool_name=call["name"],
                args=dict(call.get("args") or {}),
            )
            if self._skill_tools.handles(request.tool_name):
                decisions.append(
                    {
                        "tool_call_id": request.tool_call_id,
                        "tool_name": request.tool_name,
                        "mcp_server": "runtime",
                        "args": request.args,
                        "review_result": ReviewDecision.ALLOW.value,
                        "decision": ReviewDecision.ALLOW.value,
                        "reason": "内置能力切换工具",
                        "rule": "builtin_tool",
                        "code": None,
                        "review_mode": context.review_mode,
                    }
                )
                continue
            reviewed_calls += 1
            outcome = await self._policy.review(request, context)
            mcp_server = self._catalog.mcp_server_for(request.tool_name)
            decisions.append(
                {
                    "tool_call_id": request.tool_call_id,
                    "tool_name": request.tool_name,
                    "mcp_server": mcp_server,
                    "args": request.args,
                    "review_result": outcome.decision.value,
                    "decision": outcome.decision.value,
                    "reason": outcome.reason,
                    "rule": outcome.rule,
                    "code": outcome.code,
                    "review_mode": context.review_mode,
                }
            )
            event = ReviewDecisionData(
                tenant_id=str(state.get("tenant_id", "")),
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                mcp_server=mcp_server,
                input=request.args,
                decision=outcome.decision,
                reason=outcome.reason,
                rule=outcome.rule,
                review_mode=ReviewMode(context.review_mode),
            )
            payload = event.model_dump(mode="json")
            await self._archive.append(
                state,
                "review.decided",
                payload,
                correlation_id=request.tool_call_id,
            )
            await self._emitter.emit(state, SSEEventType.REVIEW_DECIDED, payload)
        updates: dict[str, Any] = {
            "pending_review": {"decisions": decisions},
            "tool_call_times": [
                *state.get("tool_call_times", []),
                *[now.isoformat() for _ in range(reviewed_calls)],
            ],
        }
        escalated = [
            decision
            for decision in decisions
            if decision["decision"] == ReviewDecision.ESCALATE.value
        ]
        if escalated:
            gate = PendingGate.build(
                str(state.get("session_id", "")),
                [
                    GateReviewItem(
                        tool_call_id=decision["tool_call_id"],
                        tool_name=decision["tool_name"],
                        mcp_server=decision["mcp_server"],
                        args=decision["args"],
                        reason=decision["reason"],
                    )
                    for decision in escalated
                ],
                actor_kind=str(state.get("actor_kind", "main_assistant")),
                actor_id=str(state.get("actor_id", "main")),
                run_id=str(state.get("run_id", "")),
                user_id=str(state.get("user_id", "")),
                tenant_id=str(state.get("tenant_id", "")),
            )
            updates["pending_gate"] = gate.to_payload()
        else:
            updates["pending_gate"] = None
        return updates

    async def resolve_gate(self, state: AgentState, response: Any) -> dict[str, Any]:
        gate = state["pending_gate"] or {}
        action = response.get("action") if isinstance(response, dict) else None
        args_override = response.get("args") if isinstance(response, dict) else None
        edits = response.get("edits") if isinstance(response, dict) else None
        context = self._review_context(state, datetime.now(UTC))
        pending = state.get("pending_review") or {}
        decisions = [dict(item) for item in pending.get("decisions", [])]
        for decision in decisions:
            if decision["decision"] != ReviewDecision.ESCALATE.value:
                continue
            self._apply_gate_response(decision, action, args_override, edits or {}, context)
        resolved = [
            ReviewDecisionData(
                tenant_id=str(state.get("tenant_id", "")),
                tool_call_id=decision["tool_call_id"],
                tool_name=decision["tool_name"],
                mcp_server=decision["mcp_server"],
                input=decision["args"],
                decision=ReviewDecision(decision["decision"]),
                reason=decision["reason"],
                rule=decision["rule"],
                review_mode=ReviewMode(decision["review_mode"]),
            )
            for decision in decisions
            if decision["review_result"] == ReviewDecision.ESCALATE.value
        ]
        try:
            resolved_action = InterruptAction(action)
        except ValueError:
            resolved_action = InterruptAction.REJECT
        payload = InterruptResolvedData(
            tenant_id=str(state.get("tenant_id", "")),
            interrupt_id=str(gate.get("interrupt_id", "")),
            action=resolved_action,
            decisions=resolved,
        ).model_dump(mode="json")
        await self._archive.append(
            state,
            "interrupt.resolved",
            payload,
            correlation_id=str(gate.get("interrupt_id", "")),
        )
        await self._emitter.emit(state, SSEEventType.INTERRUPT_RESOLVED, payload)
        return {"pending_review": {"decisions": decisions}, "pending_gate": None}

    def _apply_gate_response(
        self,
        decision: dict[str, Any],
        action: str | None,
        args_override: dict[str, Any] | None,
        edits: dict[str, dict[str, Any]],
        context: ReviewContext,
    ) -> None:
        if action == InterruptAction.CONFIRM.value:
            decision["decision"] = ReviewDecision.ALLOW.value
            decision["reason"] = "用户已确认"
            decision["rule"] = "human_confirm"
            decision["code"] = None
            return
        if action == InterruptAction.REJECT.value:
            decision["decision"] = ReviewDecision.DENY.value
            decision["reason"] = "用户拒绝了该查询"
            decision["rule"] = "human_reject"
            decision["code"] = "USER_REJECTED"
            return
        if action == InterruptAction.EDIT.value:
            if edits:
                new_args = edits.get(decision["tool_call_id"])
                if new_args is None:
                    decision["decision"] = ReviewDecision.DENY.value
                    decision["reason"] = "批量编辑必须逐项指定全部待确认调用"
                    decision["rule"] = "human_edit"
                    decision["code"] = "EDIT_TARGET_REQUIRED"
                    return
            else:
                new_args = args_override
            new_args = new_args or decision["args"]
            decision["args"] = dict(new_args)
            evaluation = self._policy.evaluate_rules(
                ReviewRequest(
                    tool_call_id=decision["tool_call_id"],
                    tool_name=decision["tool_name"],
                    args=decision["args"],
                ),
                context,
            )
            if not evaluation.allowed:
                primary = evaluation.primary
                assert primary is not None
                decision["decision"] = ReviewDecision.DENY.value
                decision["reason"] = primary.message
                decision["rule"] = primary.rule
                decision["code"] = primary.code
            else:
                decision["decision"] = ReviewDecision.ALLOW.value
                decision["reason"] = "用户已编辑参数并确认"
                decision["rule"] = "human_edit"
                decision["code"] = None
            return
        decision["decision"] = ReviewDecision.DENY.value
        decision["reason"] = "无法识别的确认响应"
        decision["rule"] = "human_gate"
        decision["code"] = "INVALID_RESPONSE"


class ToolExecutor:
    """Executes reviewed tool calls (including built-in skill tools) and emits their events."""

    def __init__(
        self,
        registry: dict[str, ToolFn],
        skill_tools: SkillActivationTools,
        prompts: PromptComposer,
        artifacts: ArtifactPublisher,
        tool_timeout_seconds: float,
        emitter: SessionEventEmitter,
        operations: OperationStoreGateway,
        archive: ArchiveCapture,
        declarations: McpDeclarationPublisher,
    ) -> None:
        self._registry = registry
        self._skill_tools = skill_tools
        self._prompts = prompts
        self._artifacts = artifacts
        self._tool_timeout_seconds = tool_timeout_seconds
        self._emitter = emitter
        self._operations = operations
        self._archive = archive
        self._declarations = declarations

    async def execute(self, state: AgentState) -> dict[str, Any]:
        decisions = (state.get("pending_review") or {}).get("decisions", [])
        state = dict(state)
        recovered = await self._recover_terminal_results(state, decisions)
        results: list[ToolMessage | None] = [None] * len(decisions)
        intents: dict[str, UUID] = {}
        active_skills = list(state.get("active_skills", []))
        artifacts = list(state.get("artifacts", []))
        pending: list[tuple[int, dict[str, Any]]] = []
        waits: list[dict[str, Any]] = []
        available_tools = state.get("available_tools")
        for index, decision in enumerate(decisions):
            if decision["decision"] != ReviewDecision.ALLOW.value:
                denied = self._denied_tool_message(decision)
                archived = await self._archive.append(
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
                self._archive.bind_message(state, denied, archived.record_id)
                results[index] = denied
                continue
            archived_intent = await self._archive.append(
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
            intents[decision["tool_call_id"]] = archived_intent.record_id
            if decision["tool_call_id"] in recovered:
                execution = recovered[decision["tool_call_id"]]
                if self._is_operation_accepted(execution):
                    operation = await self._accept_operation(state, decision, execution.payload)
                    if not operation.terminal:
                        waits.append(
                            {
                                "operation_id": operation.operation_id,
                                "tool_call_id": operation.tool_call_id,
                                "tool_name": operation.tool_name,
                                "correlation_id": operation.correlation_id,
                            }
                        )
                        await self._archive_result(
                            state, decision, execution, archived_intent.record_id
                        )
                        continue
                archived_result = await self._archive_result(
                    state, decision, execution, archived_intent.record_id
                )
                declarations = await self._declarations.publish(
                    state,
                    decision,
                    execution.envelope,
                    archived_result.record_id,
                    archived_intent.record_id,
                )
                await self._emit_tool_completed(state, decision, execution)
                results[index] = self._tool_message(decision, execution.payload, declarations)
                continue
            if self._skill_tools.handles(decision["tool_name"]):
                outcome = self._skill_tools.execute(
                    decision["tool_name"], decision["args"], active_skills
                )
                active_skills = outcome.active_skills
                if outcome.available_tools is not None:
                    available_tools = sorted({*(available_tools or []), *outcome.available_tools})
                if outcome.event is not None and outcome.event_type is not None:
                    event_data = outcome.event.model_dump(mode="json")
                    event_data["tenant_id"] = str(state.get("tenant_id", ""))
                    await self._emitter.emit(state, outcome.event_type, event_data)
                raw_message = self._raw_tool_message(decision, outcome.payload)
                archived = await self._archive.append(
                    state,
                    "tool.result",
                    {
                        "tool_call_id": decision["tool_call_id"],
                        "tool_name": decision["tool_name"],
                        "input": decision["args"],
                        "output": outcome.payload,
                        "status": "success",
                        "message": raw_message.model_dump(mode="json"),
                    },
                    correlation_id=decision["tool_call_id"],
                    references=[archived_intent.record_id],
                )
                if archived is None:
                    raise ArchiveUnavailable("tool result archive barrier is not configured")
                self._archive.bind_message(state, raw_message, archived.record_id)
                results[index] = self._tool_message(decision, outcome.payload)
                continue
            await self._emit_tool_started(state, decision)
            pending.append((index, decision))
        started = await self._start_operations(state, [decision for _, decision in pending])
        if pending:
            executions = await asyncio.gather(
                *(self._run_tool(state, decision) for _index, decision in pending)
            )
            for (index, decision), execution in zip(pending, executions, strict=True):
                accepted = self._is_operation_accepted(execution)
                execution = await self._record_outcome(started[decision["tool_call_id"]], execution)
                if accepted:
                    operation = await self._accept_operation(state, decision, execution.payload)
                    if not operation.terminal:
                        waits.append(
                            {
                                "operation_id": operation.operation_id,
                                "tool_call_id": operation.tool_call_id,
                                "tool_name": operation.tool_name,
                                "correlation_id": operation.correlation_id,
                            }
                        )
                        await self._archive_result(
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
                archived_result = await self._archive_result(
                    state, decision, execution, intents[decision["tool_call_id"]]
                )
                declarations = await self._declarations.publish(
                    state,
                    decision,
                    execution.envelope,
                    archived_result.record_id,
                    intents[decision["tool_call_id"]],
                )
                await self._emit_tool_completed(state, decision, execution)
                results[index] = self._tool_message(decision, execution.payload, declarations)
                if (
                    execution.artifact_id is not None
                    and execution.artifact_event is not None
                    and execution.artifact_event.validation_state
                    in {ArtifactValidationState.VERIFIED, ArtifactValidationState.UNVERIFIED}
                ):
                    # Failed and indeterminate explorations remain visible, but are
                    # not candidates available to downstream verified work.
                    artifacts.append(execution.artifact_id)
        return {
            "messages": [message for message in results if message is not None],
            "pending_review": None,
            "active_skills": active_skills,
            "available_tools": available_tools,
            "artifacts": artifacts,
            "pending_waits": waits,
        }

    async def _start_operations(
        self, state: AgentState, decisions: list[dict[str, Any]]
    ) -> dict[str, Operation]:
        started: dict[str, Operation] = {}
        for decision in decisions:
            tool_call_id = decision["tool_call_id"]
            actor_id = str(state.get("actor_id", "main"))
            work_id = str(state.get("work_id") or state.get("team_task_id") or "")
            operation = Operation(
                operation_id=(f"tool:{state['session_id']}:{actor_id}:{work_id}:{tool_call_id}"),
                session_id=UUID(str(state["session_id"])),
                tool_call_id=tool_call_id,
                tool_name=decision["tool_name"],
                correlation_id=tool_call_id,
                idempotency_key=f"{state['session_id']}:{actor_id}:{work_id}:{tool_call_id}",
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
                        error={
                            "code": "OUTCOME_UNKNOWN",
                            "message": "工具是否已执行尚未确定，请先按幂等键恢复原结果",
                            "retryable": False,
                            "details": {
                                "tool": decision["tool_name"],
                                "idempotency_key": existing.idempotency_key,
                            },
                        },
                    ),
                    f"attempt:{operation.operation_id}",
                )
            started[tool_call_id] = existing
        return started

    async def _record_outcome(
        self, operation: Operation, execution: ToolExecution
    ) -> ToolExecution:
        if self._is_operation_accepted(execution):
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

    async def _recover_terminal_results(
        self, state: AgentState, decisions: list[dict[str, Any]]
    ) -> dict[str, ToolExecution]:
        method = getattr(self._operations, "get_by_tool_call_async", None)
        if method is None:
            return {}
        recovered: dict[str, ToolExecution] = {}
        for decision in decisions:
            operation = await method(
                decision["tool_call_id"],
                session_id=str(state["session_id"]),
                actor_id=str(state.get("actor_id", "main")),
                work_id=str(state.get("work_id") or state.get("team_task_id") or ""),
            )
            if (
                operation is None
                or (not operation.terminal and operation.status != "pending")
                or operation.tool_name != decision["tool_name"]
            ):
                continue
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

    @staticmethod
    def _is_operation_accepted(execution: ToolExecution) -> bool:
        return (
            execution.status == ToolCallStatus.SUCCESS
            and isinstance(execution.payload, dict)
            and execution.payload.get("pending") is True
            and isinstance(execution.payload.get("operation_id"), str)
        )

    async def _accept_operation(
        self, state: AgentState, decision: dict[str, Any], payload: dict[str, Any]
    ) -> Operation:
        previous = await self._operations.get_by_tool_call_async(
            decision["tool_call_id"],
            session_id=str(state["session_id"]),
            actor_id=str(state.get("actor_id", "main")),
            work_id=str(state.get("work_id") or state.get("team_task_id") or ""),
        )
        operation = Operation(
            operation_id=payload["operation_id"],
            session_id=UUID(str(state["session_id"])),
            tool_call_id=decision["tool_call_id"],
            tool_name=decision["tool_name"],
            correlation_id=str(payload.get("correlation_id") or decision["tool_call_id"]),
            idempotency_key=str(payload.get("idempotency_key") or decision["tool_call_id"]),
            status="pending",
            run_id=str(state.get("run_id", "")),
            actor_kind=str(state.get("actor_kind", "main_assistant")),
            actor_id=str(state.get("actor_id", "main")),
            work_id=str(state.get("work_id") or state.get("team_task_id") or ""),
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
        return operation

    def _denied_tool_message(self, decision: dict[str, Any]) -> ToolMessage:
        payload = {
            "ok": False,
            "decision": "deny",
            "tool": decision["tool_name"],
            "review_result": decision["review_result"],
            "reason": decision["reason"],
            "error": {
                "code": "REVIEW_DENIED",
                "message": decision["reason"],
                "retryable": False,
                "details": {
                    "rule": decision["rule"],
                    "review_code": decision.get("code"),
                },
            },
        }
        return self._tool_message(decision, payload)

    def _raw_tool_message(self, decision: dict[str, Any], payload: Any) -> ToolMessage:
        return ToolMessage(
            content=json.dumps(payload, ensure_ascii=False, default=str),
            tool_call_id=decision["tool_call_id"],
            name=decision["tool_name"],
        )

    def _tool_message(
        self,
        decision: dict[str, Any],
        payload: Any,
        declarations: list[dict[str, Any]] | None = None,
    ) -> ToolMessage:
        pinned = None
        if declarations:
            payload = {**payload, "mcp_declarations": declarations}
            pinned = {"mcp_declarations": declarations}
        return ToolMessage(
            content=self._prompts.truncate_tool_output(
                payload, tool=decision["tool_name"], pinned=pinned
            ),
            tool_call_id=decision["tool_call_id"],
            name=decision["tool_name"],
        )

    async def _archive_result(
        self,
        state: AgentState,
        decision: dict[str, Any],
        execution: ToolExecution,
        intent_id: UUID,
    ) -> Any:
        archived = await self._archive.append(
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
                "deterministic_evidence": DeterministicEvidence.capture(
                    decision, execution.payload
                ),
                "message": self._raw_tool_message(decision, execution.payload).model_dump(
                    mode="json"
                ),
            },
            correlation_id=decision["tool_call_id"],
            references=[intent_id],
        )
        if archived is None:
            raise ArchiveUnavailable("tool result archive barrier is not configured")
        self._archive.bind_message(
            state,
            self._raw_tool_message(decision, execution.transport_payload or execution.payload),
            archived.record_id,
        )
        return archived

    async def _emit_tool_started(self, state: AgentState, decision: dict[str, Any]) -> None:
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

    def _timeout_for(self, fn: ToolFn) -> float:
        if isinstance(fn, TimedToolInvoker):
            return fn.timeout_seconds
        return self._tool_timeout_seconds

    async def _run_tool(self, state: AgentState, decision: dict[str, Any]) -> ToolExecution:
        started = time.monotonic()
        attempts: tuple[dict[str, Any], ...] = ()
        status = ToolCallStatus.SUCCESS
        error: dict[str, Any] | None = None
        try:
            fn = self._registry.get(decision["tool_name"])
            if fn is None:
                raise LookupError(f"tool not registered: {decision['tool_name']}")
            timeout_seconds = self._timeout_for(fn)
            if isinstance(fn, ToolInvoker):
                context = ToolContext(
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
                        if state.get("actor_kind") == "teammate"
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
        artifact_event: ArtifactCreatedData | None = None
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

    async def _emit_tool_completed(
        self, state: AgentState, decision: dict[str, Any], execution: ToolExecution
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
        if (
            decision["tool_name"] == "memory_index_create"
            and execution.status == ToolCallStatus.SUCCESS
        ):
            await self._declarations.accepted(state, decision)
        if decision["tool_name"] == "memory_hot_note_update":
            declared = MemoryEventTranslator.update(execution.payload)
            if declared is not None:
                note = declared.note
                for event in declared.events:
                    await self._emitter.emit(
                        state,
                        SSEEventType.MEMORY_HOT_NOTE_UPDATED,
                        {
                            "event_id": str(event.event_id),
                            "tenant_id": str(state.get("tenant_id", "")),
                            "version": note.version,
                            "revision_id": str(note.revision_id),
                            "content_sha256": note.content_sha256,
                            "note": note.model_dump(mode="json"),
                            "provenance": "agent_summary",
                        },
                    )
        if decision["tool_name"] in {"memory_index_create", "memory_index_revise"}:
            declared = MemoryEventTranslator.index_update(execution.payload)
            if declared is not None:
                index = declared.index
                for event in declared.events:
                    await self._emitter.emit(
                        state,
                        SSEEventType(event.type),
                        {
                            "event_id": str(event.event_id),
                            "tenant_id": str(state.get("tenant_id", "")),
                            "version": index.version,
                            "index_id": str(index.index_id),
                            "content_sha256": index.content_sha256,
                            "index": index.model_dump(mode="json"),
                            "provenance": "agent_summary",
                        },
                    )
        if execution.artifact_event is not None:
            await self._emitter.emit(
                state,
                SSEEventType.ARTIFACT_CREATED,
                execution.artifact_event.model_dump(mode="json"),
            )


class ReActGraph:
    """Generic ReAct graph: agent -> auto_review -> (human_gate) -> tools -> agent, or END.

    Unified research tasks and their teammates share this graph and differ only by
    configuration; legacy stage sessions use the same graph for historical read-only
    compatibility. Prompt building, review coordination and tool execution are delegated
    to collaborators.
    """

    def __init__(
        self,
        llm: BaseChatModel,
        tools: dict[str, ToolFn] | None = None,
        checkpointer: Any = None,
        *,
        policy: ReviewPolicy | None = None,
        skills: SkillRegistry | None = None,
        catalog: ToolCatalog | None = None,
        events: EventWriter | None = None,
        tool_timeout_seconds: float = 10.0,
        context_budget: ContextBudget | None = None,
        operations: OperationStore | None = None,
        archive: ArchiveRecorder | None = None,
        declarations: Any | None = None,
    ) -> None:
        self._llm = llm
        self._checkpointer = checkpointer
        resolved_skills = skills or SkillRegistry.default()
        resolved_catalog = catalog or ToolCatalog.default()
        skill_tools = SkillActivationTools(resolved_skills)
        emitter = SessionEventEmitter(events or NullEventWriter())
        self._operation_store = operations or NullOperationStore()
        capture = ArchiveCapture(archive)
        declarations = McpDeclarationPublisher(
            events or NullEventWriter(), capture, decisions=declarations
        )
        self._prompts = PromptComposer(
            resolved_skills,
            resolved_catalog,
            skill_tools,
            context_budget or ContextBudget(),
        )
        registry = dict(tools or {})
        registry["memory_index_ignore"] = SuggestionDecisionTool(declarations)
        self._tools = ToolExecutor(
            registry,
            skill_tools,
            self._prompts,
            ArtifactPublisher(),
            tool_timeout_seconds,
            emitter,
            OperationStoreGateway(self._operation_store),
            capture,
            declarations,
        )
        self._archive = capture
        resolved_policy = policy or ReviewPolicy(
            DeterministicReviewRules.default(resolved_skills, resolved_catalog)
        )
        self._review = ReviewCoordinator(
            resolved_policy, resolved_catalog, skill_tools, emitter, capture
        )

    async def _agent_node(self, state: AgentState) -> dict[str, Any]:
        schemas = self._prompts.schemas_for(state)
        llm = self._llm.bind_tools(schemas)
        window = self._prompts.window_for(state, schemas)
        prompt = SystemMessage(content=window.system_prompt)
        await self._archive.ensure_messages(state)
        trim_references: list[UUID] = []
        trim_details: list[dict[str, Any]] = []
        for message in state["messages"]:
            sent = next(
                (candidate for candidate in window.messages if candidate.id == message.id), None
            )
            if sent is not None and sent.content == message.content:
                continue
            reference = self._archive.reference_for_message(state, message)
            if reference is None:
                raise ArchiveUnavailable("trimmed message has no permanent raw record")
            trim_references.append(reference)
            trim_details.append(
                {
                    "record_id": str(reference),
                    "message_id": message.id,
                    "omitted": sent is None,
                    "truncated": sent is not None,
                    "original_chars": len(str(message.content)),
                }
            )
        if window.dropped_messages or window.truncated_messages:
            await self._archive.append(
                state,
                "context.trimmed",
                {
                    "dropped_messages": window.dropped_messages,
                    "truncated_messages": window.truncated_messages,
                    "prompt_trimmed": True,
                    "raw_records_retained": True,
                    "omitted_records": trim_details,
                    "omitted_record_ids": [str(ref) for ref in trim_references],
                },
                references=trim_references,
            )
        await self._archive.append(
            state,
            "model.request",
            {
                "messages": [
                    message.model_dump(mode="json") for message in [prompt, *window.messages]
                ],
                "tools": schemas,
                "prompt_trimmed": bool(window.dropped_messages or window.truncated_messages),
                "context_trim_record_ids": [str(ref) for ref in trim_references],
            },
            references=trim_references,
        )
        drain = getattr(llm, "drain_observed_interactions", None)
        if drain is not None:
            drain()
        try:
            response = await llm.ainvoke([prompt, *window.messages])
        except Exception as exc:
            observations = drain() if drain is not None else ()
            for interaction in observations:
                await self._archive.append(
                    state, "model.interaction", self._interaction_payload(interaction)
                )
            await self._archive.append(
                state, "model.error", {"type": type(exc).__name__, "message": str(exc)}
            )
            raise
        observations = drain() if drain is not None else getattr(llm, "observed_interactions", ())
        for interaction in observations:
            await self._archive.append(
                state, "model.interaction", self._interaction_payload(interaction)
            )
        response_payload = response.model_dump(mode="json")
        response_payload["message_id"] = response.id
        archived_response = await self._archive.append(state, "model.response", response_payload)
        if archived_response is None:
            raise ArchiveUnavailable("model response archive barrier is not configured")
        self._archive.bind_message(state, response, archived_response.record_id)
        return {"messages": [response]}

    @staticmethod
    def _interaction_payload(interaction: Any) -> dict[str, Any]:
        if hasattr(interaction, "to_payload"):
            return {"raw": interaction.to_payload()}
        if isinstance(interaction, dict):
            if "phase" in interaction and "raw" in interaction:
                return {"raw": interaction}
            return interaction
        if hasattr(interaction, "phase") and hasattr(interaction, "raw"):
            return {
                "raw": {
                    "phase": interaction.phase,
                    "raw": interaction.raw,
                    "attempt": getattr(interaction, "attempt", 1),
                    "model": getattr(interaction, "model", None),
                }
            }
        return {"raw": interaction}

    async def _auto_review_node(self, state: AgentState) -> dict[str, Any]:
        return await self._review.auto_review(state)

    async def _human_gate_node(self, state: AgentState) -> dict[str, Any]:
        gate = state["pending_gate"] or {}
        response = interrupt(
            {"interrupt_id": gate.get("interrupt_id"), "reviews": gate.get("reviews", [])}
        )
        return await self._review.resolve_gate(state, response)

    async def _tools_node(self, state: AgentState) -> dict[str, Any]:
        return await self._tools.execute(state)

    @staticmethod
    def _route_after_tools(state: AgentState) -> str:
        return END if state.get("pending_waits") else "agent"

    @staticmethod
    def _route_after_agent(state: AgentState) -> str:
        last = state["messages"][-1]
        return "auto_review" if getattr(last, "tool_calls", None) else END

    @staticmethod
    def _route_after_review(state: AgentState) -> str:
        return "human_gate" if state.get("pending_gate") else "tools"

    @staticmethod
    def _route_after_gate(state: AgentState) -> str:
        return "tools"

    def compile(self):
        graph = StateGraph(AgentState)
        graph.add_node("agent", self._agent_node)
        graph.add_node("auto_review", self._auto_review_node)
        graph.add_node("human_gate", self._human_gate_node)
        graph.add_node("tools", self._tools_node)
        graph.add_edge(START, "agent")
        graph.add_conditional_edges(
            "agent", self._route_after_agent, {"auto_review": "auto_review", END: END}
        )
        graph.add_conditional_edges(
            "auto_review",
            self._route_after_review,
            {"human_gate": "human_gate", "tools": "tools"},
        )
        graph.add_conditional_edges("human_gate", self._route_after_gate, {"tools": "tools"})
        graph.add_conditional_edges("tools", self._route_after_tools, {"agent": "agent", END: END})
        return graph.compile(checkpointer=self._checkpointer)
