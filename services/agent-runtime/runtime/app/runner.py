from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID, uuid5

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command
from sextans.common import Uuid7
from sextans.contracts import (
    ActorKind,
    ErrorCode,
    HandoffConfirmedEvent,
    InterruptRequestedData,
    InterruptResponse,
    MessageCompletedData,
    MessageStatus,
    OperationCompletedData,
    OperationWaitingData,
    PendingReviewItem,
    ReviewDecision,
    RunCompletedData,
    RunState,
    RunStatus,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SessionStatusData,
    SSEEventType,
    ToolCallCompletedData,
    ToolCallStatus,
)
from sextans.contracts.goals import GoalSnapshot

from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.model import ArchiveUnavailable
from runtime.app.archive.repository import ArchiveRecorder
from runtime.app.context import ToolResultRetention
from runtime.app.conversation import ToolCallPairing
from runtime.app.declarations import AsyncDeclarationConverter
from runtime.app.events import EventActorEnvelope, EventWriter
from runtime.app.gate.idempotency import (
    IdempotencyStore,
    InMemoryIdempotencyStore,
    ResumeReceipt,
    ResumeReservation,
)
from runtime.app.gate.model import InterruptNotPending
from runtime.app.goal_budget import GoalMeter, GoalStopped, current_account
from runtime.app.graph import AgentState
from runtime.app.handoff.consumer import HandoffInitializationError
from runtime.app.operations import (
    InMemoryOperationStore,
    Operation,
    OperationStore,
    OperationStoreGateway,
)
from runtime.app.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)


@dataclass
class StreamedReply:
    """Accumulates streamed assistant text so a cancelled run can persist its partial output."""

    text: str = ""


class RunOrchestrator:
    """Runs one turn of the ReAct graph and emits runtime events to Redis Streams."""

    _RESERVATION_TTL_SECONDS = 60

    def __init__(
        self,
        graph: Any,
        events: EventWriter,
        idempotency: IdempotencyStore | None = None,
        skills: SkillRegistry | None = None,
        run_timeout_seconds: float = 300.0,
        operations: OperationStore | None = None,
        archive: ArchiveRecorder | None = None,
        declarations: Any | None = None,
        tool_result_retention: ToolResultRetention | None = None,
        goal_meter: GoalMeter | None = None,
    ) -> None:
        self._goal_meter = goal_meter
        self._graph = graph
        self._events = events
        self._idempotency = idempotency or InMemoryIdempotencyStore()
        self._skills = skills or SkillRegistry.default()
        self._run_timeout_seconds = run_timeout_seconds
        self._operations = OperationStoreGateway(operations or InMemoryOperationStore())
        self._archive = ArchiveCapture(archive)
        self._declarations = AsyncDeclarationConverter(self._archive, declarations)
        self._tool_retention = tool_result_retention or ToolResultRetention()

    def _stored_tool_message(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        payload: dict[str, Any],
        hints: list[dict[str, Any]],
        session_used_chars: int,
        status: str,
    ) -> ToolMessage:
        stored_payload = {**payload, "mcp_declarations": hints} if hints else payload
        pinned = {"mcp_declarations": hints} if hints else None
        content = self._tool_retention.stored_content(
            stored_payload,
            tool=tool_name,
            session_used_chars=session_used_chars,
            pinned=pinned,
        )
        return ToolMessage(
            content=content,
            tool_call_id=tool_call_id,
            name=tool_name,
            status=status,
        )

    @staticmethod
    def _text_of(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "") if isinstance(part, dict) else str(part) for part in content
            )
        return str(content)

    @staticmethod
    def _config(session_id: UUID, execution_id: str | None = None) -> dict[str, Any]:
        return {"configurable": {"thread_id": execution_id or str(session_id)}}

    @staticmethod
    def _resume_config(request: RuntimeResumeRequest) -> dict[str, Any]:
        return RunOrchestrator._config(request.session_id, request.execution_id)

    async def _stream(
        self,
        graph_input: Any,
        config: dict[str, Any],
        session_id: UUID,
        run_id: str,
        reply: StreamedReply,
        actor: dict[str, Any] | None = None,
    ) -> None:
        async for chunk, metadata in self._graph.astream(
            graph_input, config=config, stream_mode="messages"
        ):
            if metadata.get("langgraph_node") != "agent":
                continue
            text = self._text_of(chunk.content)
            if not text:
                continue
            reply.text += text
            await self._events.emit(
                session_id,
                SSEEventType.MESSAGE_DELTA,
                EventActorEnvelope.from_identity({"run_id": run_id, "delta": text}, actor),
            )

    async def _emit_status(
        self,
        session_id: UUID,
        tenant_id: UUID,
        run_id: str,
        state: RunState,
        actor: dict[str, Any] | None = None,
    ) -> None:
        await self._events.emit(
            session_id,
            SSEEventType.SESSION_STATUS,
            EventActorEnvelope.from_identity(
                {
                    **SessionStatusData(
                        tenant_id=str(tenant_id), run_id=run_id, status=state
                    ).model_dump(mode="json"),
                    **((actor or {}) if actor else {}),
                },
                actor,
            ),
        )

    async def _emit_run_completed(
        self,
        session_id: UUID,
        run_id: str,
        status: RunStatus,
        actor: dict[str, Any] | None = None,
        summary: str | None = None,
        error: dict[str, Any] | None = None,
        raw_record_refs: list[str] | None = None,
    ) -> None:
        identity = actor or {}
        await self._events.emit(
            session_id,
            SSEEventType.RUN_COMPLETED,
            EventActorEnvelope.from_identity(
                RunCompletedData(
                    run_id=run_id,
                    status=status,
                    actor_kind=identity.get("actor_kind", "main_assistant"),
                    actor_id=identity.get("actor_id", "main"),
                    teammate_id=(
                        str(identity.get("actor_id", "")).removeprefix("teammate:")
                        if ActorKind.is_teammate(identity.get("actor_kind"))
                        else None
                    ),
                    summary=summary,
                    error=error,
                    raw_record_refs=raw_record_refs or [],
                ).model_dump(mode="json"),
                actor,
            ),
        )

    async def _emit_message_completed(
        self,
        session_id: UUID,
        tenant_id: UUID,
        run_id: str,
        text: str,
        status: MessageStatus,
        actor: dict[str, Any] | None = None,
        raw_record_refs: list[str] | None = None,
    ) -> None:
        await self._events.emit(
            session_id,
            SSEEventType.MESSAGE_COMPLETED,
            EventActorEnvelope.from_identity(
                MessageCompletedData(
                    run_id=run_id,
                    tenant_id=str(tenant_id),
                    content=[{"type": "text", "text": text}],
                    status=status,
                    actor_kind=(actor or {}).get("actor_kind", "main_assistant"),
                    actor_id=(actor or {}).get("actor_id", "main"),
                    raw_record_refs=raw_record_refs or [],
                ).model_dump(mode="json"),
                actor,
            ),
        )

    async def _finish(
        self,
        session_id: UUID,
        tenant_id: UUID,
        run_id: str,
        streamed: str,
        config: dict[str, Any],
        graph_input: Any,
    ) -> bool:
        snapshot = await self._graph.aget_state(config)
        waits = list(snapshot.values.get("pending_waits", []))
        actor_values = snapshot.values
        snapshot_actor = {
            "actor_kind": actor_values.get("actor_kind", "main_assistant"),
            "actor_id": actor_values.get("actor_id", "main"),
            "team_task_id": actor_values.get("team_task_id"),
        }
        if waits:
            messages = snapshot.values.get("messages", [])
            if (
                snapshot.values.get("goal") and messages
                and isinstance(messages[-1], AIMessage) and not messages[-1].tool_calls
            ):
                await self._archive.ensure_messages(dict(snapshot.values))
                await self._emit_message_completed(
                    session_id, tenant_id, run_id, self._text_of(messages[-1].content),
                    MessageStatus.COMPLETED, snapshot_actor,
                )
            await self._events.emit(
                session_id,
                SSEEventType.OPERATION_WAITING,
                EventActorEnvelope.from_identity(
                    OperationWaitingData(
                        run_id=run_id,
                        tenant_id=str(tenant_id),
                        operation_ids=[item["operation_id"] for item in waits],
                    ).model_dump(mode="json"),
                    snapshot_actor,
                ),
            )
            await self._emit_status(
                session_id, tenant_id, run_id, RunState.WAITING, snapshot_actor
            )
            await self._emit_run_completed(
                session_id, run_id, RunStatus.WAITING, snapshot_actor
            )
            return False
        if snapshot.interrupts:
            value = snapshot.interrupts[0].value or {}
            requested = InterruptRequestedData(
                tenant_id=str(tenant_id),
                run_id=run_id,
                interrupt_id=str(value.get("interrupt_id", "")),
                reviews=[PendingReviewItem(**item) for item in value.get("reviews", [])],
                actor_kind=snapshot.values.get("actor_kind", "main_assistant"),
                actor_id=snapshot.values.get("actor_id", "main"),
                user_id=str(snapshot.values.get("user_id", "")) or None,
                teammate_id=(
                    str(snapshot.values.get("actor_id", "")).removeprefix("teammate:")
                    if ActorKind.is_teammate(snapshot.values.get("actor_kind"))
                    else None
                ),
            )
            archive_state = dict(snapshot.values)
            archive_state.update(
                {
                    "session_id": str(session_id),
                    "tenant_id": str(tenant_id),
                    "run_id": run_id,
                }
            )
            interrupt_payload = EventActorEnvelope.from_identity(
                requested.model_dump(mode="json"), snapshot_actor
            )
            await self._archive.append(
                archive_state,
                "interrupt.requested",
                interrupt_payload,
                correlation_id=requested.interrupt_id,
            )
            # Mark the session interrupted before advertising the pending gate so a
            # confirmation arriving right after the card is shown can claim the session.
            if ActorKind.is_teammate(snapshot_actor["actor_kind"]):
                await self._events.emit(
                    session_id, SSEEventType.INTERRUPT_REQUESTED, interrupt_payload
                )
                await self._emit_run_completed(
                    session_id,
                    run_id,
                    RunStatus.WAITING,
                    snapshot_actor,
                    summary="等待人工确认",
                )
            else:
                await self._emit_status(
                    session_id, tenant_id, run_id, RunState.INTERRUPTED, snapshot_actor
                )
                await self._events.emit(
                    session_id, SSEEventType.INTERRUPT_REQUESTED, interrupt_payload
                )
                # The graph turn ends at its gate. Complete this run so the
                # control plane can release its lease before another confirmation.
                await self._emit_run_completed(
                    session_id,
                    run_id,
                    RunStatus.WAITING,
                    snapshot_actor,
                    summary="等待人工确认",
                )
            return True
        final_text = streamed
        for message in reversed(snapshot.values.get("messages", [])):
            if isinstance(message, AIMessage) and not message.tool_calls:
                final_text = self._text_of(message.content)
                break
        archive_state = dict(snapshot.values)
        archive_state.update(
            {
                "session_id": str(session_id),
                "tenant_id": str(tenant_id),
                "run_id": run_id,
                "messages": snapshot.values.get("messages", []),
            }
        )
        await self._archive.ensure_messages(archive_state)
        archived = await self._archive.append(
            archive_state,
            "run.completed",
            {
                "status": "completed",
                "final_text": final_text,
            },
        )
        actor = snapshot_actor
        if ActorKind.is_main_assistant(actor["actor_kind"]):
            actor = None
        refs = [str(archived.record_id)] if archived is not None else []
        await self._emit_message_completed(
            session_id,
            tenant_id,
            run_id,
            final_text,
            MessageStatus.COMPLETED,
            actor,
            refs,
        )
        await self._emit_status(session_id, tenant_id, run_id, RunState.IDLE, actor)
        await self._emit_run_completed(
            session_id,
            run_id,
            RunStatus.COMPLETED,
            actor,
            summary=final_text,
            raw_record_refs=refs,
        )
        await self._complete_handoff_initialization(config, snapshot.values)
        return False

    async def _complete_handoff_initialization(
        self, config: dict[str, Any], values: dict[str, Any]
    ) -> None:
        """Mark a pending handoff first turn completed once a resumed turn ends normally."""
        if values.get("handoff_context") and values.get("handoff_init_status") == "pending":
            await self._graph.aupdate_state(config, {"handoff_init_status": "completed"})

    async def _emit_error(
        self,
        session_id: UUID,
        tenant_id: UUID,
        run_id: str,
        code: ErrorCode,
        message: str,
        *,
        archive_failed: bool = False,
        actor: dict[str, Any] | None = None,
    ) -> None:
        await self._events.emit(
            session_id,
            SSEEventType.ERROR,
            EventActorEnvelope.from_identity(
                {
                    "run_id": run_id,
                    "tenant_id": str(tenant_id),
                    "code": code.value,
                    "message": message,
                },
                actor,
            ),
        )
        await self._emit_status(
            session_id,
            tenant_id,
            run_id,
            RunState.ARCHIVE_FAILED if archive_failed else RunState.IDLE,
            actor,
        )
        await self._emit_run_completed(
            session_id,
            run_id,
            RunStatus.ERROR,
            actor,
            error={"code": code.value, "message": message},
        )

    async def report_failure(
        self,
        session_id: UUID,
        tenant_id: UUID,
        run_id: str,
        code: ErrorCode,
        message: str,
    ) -> None:
        await self._emit_error(session_id, tenant_id, run_id, code, message)

    async def _emit_cancelled(
        self,
        session_id: UUID,
        tenant_id: UUID,
        run_id: str,
        reply: StreamedReply,
        actor: dict[str, Any] | None = None,
    ) -> None:
        if reply.text.strip():
            await self._emit_message_completed(
                session_id, tenant_id, run_id, reply.text, MessageStatus.CANCELLED, actor
            )
        await self._emit_status(session_id, tenant_id, run_id, RunState.IDLE, actor)
        await self._emit_run_completed(
            session_id, run_id, RunStatus.CANCELLED, actor, summary=reply.text
        )

    async def _execute_turn(
        self,
        graph_input: Any,
        config: dict[str, Any],
        session_id: UUID,
        tenant_id: UUID,
        run_id: str,
    ) -> bool:
        reply = StreamedReply()
        actor = None
        if isinstance(graph_input, dict):
            actor_values = graph_input
        else:
            actor_values = (await self._graph.aget_state(config)).values
            if isinstance(graph_input, Command) and isinstance(graph_input.update, dict):
                actor_values = {**actor_values, **graph_input.update}
        if ActorKind.is_teammate(actor_values.get("actor_kind")):
            actor = {
                "actor_kind": "teammate",
                "actor_id": actor_values.get("actor_id", "main"),
                "team_task_id": actor_values.get("team_task_id"),
            }
        await self._emit_status(session_id, tenant_id, run_id, RunState.RUNNING, actor)
        account = self._goal_meter.bind(actor_values, run_id) if self._goal_meter else None
        token = current_account.set(account)
        try:
            async with asyncio.timeout(self._run_timeout_seconds):
                try:
                    await self._stream(graph_input, config, session_id, run_id, reply, actor)
                except GoalStopped:
                    if (
                        not account or not account.answer_only or actor
                        or isinstance(graph_input, Command)
                    ):
                        raise
                    saved = await self._graph.aget_state(config)
                    if saved.interrupts or saved.values.get("pending_waits"):
                        raise
                    # Keep the checkpointed user input exactly once. Close interrupted calls
                    # without executing them and allow a single text-only response.
                    account.finished = True
                    answer = {
                        "goal": None,
                        "messages": ToolCallPairing.interrupted_results(
                            saved.values["messages"], []
                        ),
                        "pending_review": None,
                    }
                    await self._stream(answer, config, session_id, run_id, reply, actor)
            await self._finish(session_id, tenant_id, run_id, reply.text, config, graph_input)
            return True
        except GoalStopped:
            await self._emit_cancelled(session_id, tenant_id, run_id, reply, actor)
            return False
        except asyncio.CancelledError:
            await self._emit_cancelled(session_id, tenant_id, run_id, reply, actor)
            raise
        except TimeoutError:
            logger.warning("run %s timed out for session %s", run_id, session_id)
            await self._emit_error(
                session_id,
                tenant_id,
                run_id,
                ErrorCode.TIMEOUT,
                "回复生成超时，请重试",
                actor=actor,
            )
            return False
        except ArchiveUnavailable:
            logger.exception("run %s archive failed for session %s", run_id, session_id)
            await self._emit_error(
                session_id,
                tenant_id,
                run_id,
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "原始运行档案不可用，已停止后续工具操作，请稍后重试",
                archive_failed=True,
                actor=actor,
            )
            return False
        except Exception:
            logger.exception("run %s failed for session %s", run_id, session_id)
            await self._emit_error(
                session_id,
                tenant_id,
                run_id,
                ErrorCode.INTERNAL,
                "回复生成失败，请重试",
                actor=actor,
            )
            return False

        finally:
            current_account.reset(token)

    async def checkpoint_for(self, session_id: UUID, execution_id: str | None = None) -> Any:
        return await self._graph.aget_state(self._config(session_id, execution_id))

    async def prepare_recovery(self, session_id: UUID) -> None:
        """Resolve an accepted tool result before replay can re-invoke its side effect."""
        snapshot = await self._graph.aget_state(self._config(session_id))
        pending = (snapshot.values.get("pending_review") or {}).get("decisions", [])
        for decision in pending:
            operation = await self._operations.get_by_tool_call_async(
                decision["tool_call_id"],
                session_id=str(session_id),
                actor_id=str(snapshot.values.get("actor_id", "main")),
                work_id=str(snapshot.values.get("work_id") or ""),
            )
            if operation is not None and operation.terminal:
                # The graph's operation store checks the same durable identity before
                # invoking the tool; recovery itself must not emit a duplicate event.
                continue

    async def _checkpoint_values(self, config: dict[str, Any]) -> dict[str, Any]:
        snapshot = await self._graph.aget_state(config)
        return snapshot.values or {}

    async def _existing_active_skills(self, config: dict[str, Any]) -> list[str] | None:
        values = await self._checkpoint_values(config)
        if "active_skills" not in values:
            return None
        return list(values["active_skills"])

    def available_tools(
        self, actor_kind: str, allowed_tools: list[str] | None, active_skills: list[str]
    ) -> list[str] | None:
        if not ActorKind.is_main_assistant(actor_kind):
            return allowed_tools
        return sorted(
            {
                *self._skills.tools_for(active_skills),
                "create_teammate",
                "get_teammate",
                "suggest_teammate",
                "create_team_task",
                "update_team_task",
                "send_team_message",
                "list_team_tasks",
            }
        )

    async def _run_active_skills(
        self, request: RuntimeRunRequest, config: dict[str, Any]
    ) -> list[str]:
        if request.active_skills:
            return list(request.active_skills)
        existing = await self._existing_active_skills(config)
        if existing is not None:
            return existing
        if request.session_kind == "research_task":
            return []
        return list(self._skills.default_for_stage(request.stage))

    async def _handoff_active_skills(
        self, event: HandoffConfirmedEvent, config: dict[str, Any]
    ) -> list[str]:
        existing = await self._existing_active_skills(config)
        if existing is not None:
            return existing
        suggested = [skill for skill in event.suggested_skills if self._skills.get(skill)]
        return suggested or list(self._skills.default_for_stage(event.stage))

    async def complete_operation(
        self, session_id: UUID, operation: Operation, event_id: str = ""
    ) -> bool:
        """Record an external completion and resume its checkpoint without polling."""
        existing = await self._operations.get_async(operation.operation_id)
        if existing is None or existing.session_id != session_id or existing.terminal:
            return False
        resumed = replace(
            existing, status=operation.status, output=operation.output, error=operation.error
        )
        if not await self._operations.complete(resumed, event_id):
            return False
        config = self._config(session_id)
        snapshot = await self._graph.aget_state(config)
        waits = list(snapshot.values.get("pending_waits", []))
        wait = next(
            (item for item in waits if item["operation_id"] == operation.operation_id), None
        )
        if snapshot.interrupts:
            return True
        if wait is None:
            return True
        resolved = [await self._operations.get_async(item["operation_id"]) for item in waits]
        if any(item is None or not item.terminal for item in resolved):
            return True
        run_id = existing.run_id
        await self._events.emit(
            session_id,
            SSEEventType.OPERATION_COMPLETED,
            EventActorEnvelope.from_state(
                snapshot.values,
                OperationCompletedData(
                    run_id=run_id,
                    tenant_id=str(snapshot.values.get("tenant_id", "")),
                    operation_id=resumed.operation_id,
                    tool_call_id=resumed.tool_call_id,
                    tool_name=resumed.tool_name,
                    correlation_id=resumed.correlation_id,
                    status=resumed.status,
                    output=resumed.output,
                    error=resumed.error,
                ).model_dump(mode="json"),
            ),
        )
        declarations = [
            await self._declarations.convert(
                snapshot.values, item.tool_call_id, item.tool_name, item.output
            )
            if item.status == "completed"
            else {"payload": item.output, "hints": [], "events": []}
            for item in resolved
            if item is not None
        ]
        for converted in declarations:
            for event_type, data in converted.get("events", []):
                await self._events.emit(
                    session_id, event_type, EventActorEnvelope.from_state(snapshot.values, data)
                )
        used = self._tool_retention.used_chars(snapshot.values.get("messages", []))
        messages: list[ToolMessage] = []
        for item, converted in zip(resolved, declarations, strict=True):
            if item is None:
                continue
            payload = (
                (item.output or {"ok": False, "error": item.error})
                if converted["payload"] is None
                else converted["payload"]
            )
            message = self._stored_tool_message(
                tool_call_id=item.tool_call_id,
                tool_name=item.tool_name,
                payload=payload,
                hints=converted["hints"],
                session_used_chars=used,
                status="error" if item.status != "completed" else "success",
            )
            message.id = str(uuid5(session_id, item.operation_id))
            used += len(message.content)
            messages.append(message)
        wakeup_run_id = f"wakeup-{Uuid7.new()}"
        await self._graph.aupdate_state(
            config,
            {"messages": messages, "pending_waits": [], "run_id": wakeup_run_id},
            as_node="tools",
        )
        await self._execute_turn(
            None, config, session_id, UUID(str(snapshot.values["tenant_id"])), wakeup_run_id
        )
        return True

    @staticmethod
    def _request_actor(request: Any) -> dict[str, Any] | None:
        if not ActorKind.is_teammate(getattr(request, "actor_kind", None)):
            return None
        return {
            "actor_kind": "teammate",
            "actor_id": request.actor_id,
            "team_task_id": str(request.team_task_id)
            if getattr(request, "team_task_id", None)
            else None,
        }

    async def finish_ignored(
        self,
        session_id: UUID,
        tenant_id: UUID,
        run_id: str,
        actor: dict[str, Any] | None = None,
    ) -> None:
        """Release a superseded wake lease without changing the saved checkpoint."""
        await self._emit_status(session_id, tenant_id, run_id, RunState.IDLE, actor)
        await self._emit_run_completed(session_id, run_id, RunStatus.COMPLETED, actor)

    async def _record_inputs(self, request, state):
        inputs = [*request.preceding_messages]
        if request.message:
            inputs.append(request.message)
        delivered = list(state.get("delivered_input_ids", []))
        messages = []
        for item in inputs:
            await self._archive.append(state, "user.input", item.model_dump(mode="json"))
            delivered.append(str(item.id))
            messages.append(HumanMessage(
                id=str(item.id), content="".join(block.text for block in item.content)
            ))
        return delivered, messages

    async def wake(self, request: RuntimeRunRequest, run_id: str) -> None:
        """Apply only completions for waits in the saved checkpoint, then resume once."""
        config = self._config(request.session_id)
        snapshot = await self._graph.aget_state(config)
        if snapshot.interrupts:
            await self.finish_ignored(
                request.session_id, request.tenant_id, run_id, self._request_actor(request)
            )
            return
        waits = list(snapshot.values.get("pending_waits", []))
        if request.wakeups and not waits and request.message is None:
            await self.finish_ignored(
                request.session_id, request.tenant_id, run_id, self._request_actor(request)
            )
            return
        waiting_ids = {item["operation_id"] for item in waits}
        accepted = [item for item in request.wakeups if item.operation_id in waiting_ids]
        if request.wakeups and not accepted and request.message is None:
            await self.finish_ignored(
                request.session_id, request.tenant_id, run_id, self._request_actor(request)
            )
            return
        seen: set[str] = set()
        for wakeup in accepted:
            if wakeup.operation_id in seen:
                continue
            seen.add(wakeup.operation_id)
            existing = await self._operations.get_async(wakeup.operation_id)
            if existing is not None and existing.terminal:
                continue
            if existing is None:
                existing = Operation(
                    operation_id=wakeup.operation_id,
                    session_id=request.session_id,
                    tool_call_id=wakeup.tool_call_id,
                    tool_name=wakeup.tool_name,
                    correlation_id=wakeup.correlation_id,
                    idempotency_key=wakeup.tool_call_id,
                    status="pending",
                    run_id=wakeup.run_id,
                )
                existing = await self._operations.start(existing)
            await self._operations.complete(
                replace(
                    existing,
                    status=wakeup.status,
                    output=wakeup.output,
                    error=wakeup.error,
                ),
                wakeup.event_id,
            )
            await self._events.emit(
                request.session_id,
                SSEEventType.OPERATION_COMPLETED,
                EventActorEnvelope.from_state(
                    snapshot.values,
                    OperationCompletedData(
                        run_id=existing.run_id,
                        tenant_id=str(request.tenant_id),
                        operation_id=wakeup.operation_id,
                        tool_call_id=wakeup.tool_call_id,
                        tool_name=wakeup.tool_name,
                        correlation_id=wakeup.correlation_id,
                        status=wakeup.status,
                        output=wakeup.output,
                        error=wakeup.error,
                    ).model_dump(mode="json"),
                ),
            )
        resolved = [await self._operations.get_async(item["operation_id"]) for item in waits]
        if accepted and any(item is None or not item.terminal for item in resolved):
            await self.finish_ignored(
                request.session_id, request.tenant_id, run_id, self._request_actor(request)
            )
            return
        declarations = []
        for wakeup in accepted:
            if wakeup.status == "completed":
                converted = await self._declarations.convert(
                    snapshot.values, wakeup.tool_call_id, wakeup.tool_name, wakeup.output
                )
            else:
                converted = {"payload": wakeup.output, "hints": [], "events": []}
            declarations.append(converted)
            for event_type, data in converted.get("events", []):
                await self._events.emit(
                    request.session_id,
                    event_type,
                    EventActorEnvelope.from_state(snapshot.values, data),
                )
        used = self._tool_retention.used_chars(snapshot.values.get("messages", []))
        messages: list[ToolMessage] = []
        for wakeup, converted in zip(accepted, declarations, strict=True):
            message = self._stored_tool_message(
                tool_call_id=wakeup.tool_call_id,
                tool_name=wakeup.tool_name,
                payload=converted["payload"] or {"ok": False, "error": wakeup.error},
                hints=converted["hints"],
                session_used_chars=used,
                status="error" if wakeup.status != "completed" else "success",
            )
            message.id = str(uuid5(request.session_id, wakeup.operation_id))
            used += len(message.content)
            messages.append(message)
            if wakeup.tool_name == "solve_model":
                await self._events.emit(
                    request.session_id,
                    SSEEventType.TOOL_CALL_COMPLETED,
                    EventActorEnvelope.from_state(
                        snapshot.values,
                        ToolCallCompletedData(
                            tenant_id=str(request.tenant_id),
                            tool_call_id=wakeup.tool_call_id,
                            tool_name="solve_model",
                            status=(
                                ToolCallStatus.SUCCESS
                                if wakeup.status == "completed"
                                else ToolCallStatus.ERROR
                            ),
                            output=wakeup.output,
                            error=wakeup.error,
                            duration_ms=self._wake_duration_ms(wakeup.output),
                            review_result=ReviewDecision.ALLOW,
                        ).model_dump(mode="json"),
                    ),
                )
        if messages:
            delivered, inputs = await self._record_inputs(
                request, {**snapshot.values, "run_id": run_id, "request_id": request.request_id}
            )
            await self._graph.aupdate_state(
                config,
                {
                    "messages": [*messages, *inputs],
                    "delivered_input_ids": delivered,
                    "pending_waits": [],
                    "run_id": run_id,
                    "goal": request.goal,
                    "request_id": request.request_id,
                    "tenant_id": str(request.tenant_id),
                    "user_id": str(request.user_id),
                    "role": request.role or snapshot.values.get("role", ""),
                },
                as_node="tools",
            )
            await self._execute_turn(None, config, request.session_id, request.tenant_id, run_id)
            return
        await self.run(request, run_id)

    @staticmethod
    def _wake_duration_ms(output: dict[str, Any] | None) -> int:
        if not isinstance(output, dict):
            return 0
        value = output.get("duration_ms")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        return 0

    async def run(self, request: RuntimeRunRequest, run_id: str) -> None:
        session_id = request.session_id
        config = self._config(session_id, request.execution_id)
        active_skills = await self._run_active_skills(request, config)
        snapshot = await self._graph.aget_state(config)
        previous = snapshot.values or {}
        if ActorKind.is_teammate(request.actor_kind) and previous:
            delivered_inputs = previous.get("delivered_input_ids", [])
            duplicate_input = (
                request.message is not None and str(request.message.id) in delivered_inputs
            )
            if duplicate_input or (
                not snapshot.next and not snapshot.interrupts and request.message is None
            ):
                return
        state: AgentState = {
            "goal": request.goal,
            "delivered_input_ids": previous.get("delivered_input_ids", []),
            "messages": [],
            "session_id": str(session_id),
            "stage": request.stage,
            "session_kind": request.session_kind,
            "tenant_id": str(request.tenant_id),
            "user_id": str(request.user_id),
            "available_skills": [skill.id for skill in self._skills.all()],
            "active_skills": active_skills,
            "artifacts": list(previous.get("artifacts", [])),
            "review_mode": request.review_mode.value,
            "tool_call_times": [],
            "request_id": request.request_id,
            "run_id": run_id,
            "role": request.role or "",
            "actor_kind": request.actor_kind,
            "actor_id": request.actor_id,
            "execution_id": request.execution_id,
            "allowed_tools": request.allowed_tools,
            "context_refs": list(request.context_refs),
            "max_tool_calls": request.max_tool_calls,
            "team_task_id": str(request.team_task_id) if request.team_task_id else None,
            "work_id": (
                str(request.team_task_id)
                if request.team_task_id
                else (
                    str(request.message.id)
                    if request.message is not None
                    else str(previous.get("work_id") or request.run_id or run_id)
                )
            ),
            "available_tools": self.available_tools(
                request.actor_kind, request.allowed_tools, active_skills
            ),
        }
        state["run_id"] = run_id
        state["delivered_input_ids"], state["messages"] = await self._record_inputs(request, state)
        prior_goal = previous.get("goal")
        # Ordinary cancelled conversations deliberately omit unanswered tool arguments.
        # A continued goal needs an explicit unknown outcome, never a fabricated success.
        if prior_goal and not snapshot.interrupts:
            state["messages"] = ToolCallPairing.interrupted_results(
                previous.get("messages", []), previous.get("pending_waits", [])
            ) + state["messages"]
        retired = prior_goal and (not request.goal or prior_goal["id"] != request.goal["id"])
        if previous.get("pending_waits") and (retired or (request.message and request.goal)):
            if retired:
                state["pending_waits"] = []
            # Close tool-call pairs before the question. LangGraph replaces each
            # pending acknowledgement in place when its actual result arrives.
            state["messages"] = [
                ToolMessage(
                    id=str(uuid5(session_id, wait["operation_id"])),
                    tool_call_id=wait["tool_call_id"], name=wait["tool_name"],
                    content='{"cancelled":true}' if retired else '{"pending":true}',
                )
                for wait in previous["pending_waits"]
            ] + state["messages"]
        await self._execute_turn(state, config, session_id, request.tenant_id, run_id)

    async def run_handoff_init(
        self,
        event: HandoffConfirmedEvent,
        run_id: str,
        resume_existing: bool = False,
    ) -> None:
        """Initialize a downstream thread from a handoff document and run its first turn."""
        session_id = UUID(event.to_session_id)
        config = self._config(session_id)
        active_skills = await self._handoff_active_skills(event, config)
        handoff_context: dict[str, Any] = {
            "handoff_id": event.handoff_id,
            "from_session_id": event.from_session_id,
            "instruction": event.instruction,
            "prompt": event.prompt,
            "payload": event.payload,
            "artifact_refs": list(event.artifact_refs),
            "suggested_skills": list(event.suggested_skills),
        }
        state: AgentState = {
            "session_id": str(session_id),
            "stage": event.stage,
            "session_kind": "legacy_stage",
            "tenant_id": event.tenant_id,
            "user_id": event.user_id,
            "available_skills": [skill.id for skill in self._skills.all()],
            "active_skills": active_skills,
            "artifacts": [],
            "review_mode": event.review_mode,
            "tool_call_times": [],
            "request_id": event.request_id,
            "handoff_context": handoff_context,
            "handoff_init_status": "pending",
        }
        if not resume_existing:
            state["messages"] = [HumanMessage(content=event.prompt)]
        await self._graph.aupdate_state(config, {"handoff_init_status": "pending"})
        completed = await self._execute_turn(
            state, config, session_id, UUID(event.tenant_id), run_id
        )
        if not completed:
            raise HandoffInitializationError("downstream first turn failed")

    async def _replay_resume(
        self, request: RuntimeResumeRequest, receipt: ResumeReceipt
    ) -> ResumeReservation:
        if receipt.interrupt_id != request.interrupt_id or receipt.actor_id != request.actor_id:
            raise InterruptNotPending(request.interrupt_id)
        if receipt.fingerprint is None:
            # A pre-upgrade receipt alone proves neither the submitted response
            # nor launch. Require the verified decision and its later resolution.
            decision = None
            for record in await self._archive.list_records(request.session_id):
                if (
                    record.actor.tenant_id != str(request.tenant_id)
                    or record.actor.session_id != str(request.session_id)
                    or record.actor.id != request.actor_id
                    or record.actor.kind != request.actor_kind
                    or record.integrity != "complete"
                    or not isinstance(record.payload, dict)
                    or record.payload.get("interrupt_id") != request.interrupt_id
                ):
                    continue
                if (
                    record.kind in {"interrupt.confirmed", "interrupt.rejected"}
                    and record.payload.get("resume_run_id") == receipt.run_id
                    and record.payload.get("idempotency_key") == request.idempotency_key
                ):
                    try:
                        decision = InterruptResponse.model_validate(record.payload.get("response"))
                    except ValueError as exc:
                        raise InterruptNotPending(request.interrupt_id) from exc
                if (
                    decision is not None
                    and record.kind == "interrupt.resolved"
                    and record.payload.get("action") == decision.action.value
                ):
                    receipt = replace(receipt, fingerprint=decision.fingerprint())
                    break
        return receipt.replay(request.interrupt_id, request.response.fingerprint())

    async def begin_resume(
        self, request: RuntimeResumeRequest, run_id: str, *, actor_is_cancelled: bool = False
    ) -> ResumeReservation:
        """Distinguish the winning delivery from a retry with the same preallocated run."""
        session_id = request.session_id
        if actor_is_cancelled:
            raise InterruptNotPending(request.interrupt_id)
        session_key = str(session_id)
        fingerprint = request.response.fingerprint()
        existing = await self._idempotency.get(
            session_key, request.idempotency_key, request.actor_id
        )
        if (
            existing is not None
            and existing.attempt_id
            and existing.reserved_at is not None
            and time.time() - existing.reserved_at >= self._RESERVATION_TTL_SECONDS
            and existing.interrupt_id == request.interrupt_id
            and existing.fingerprint == fingerprint
            and existing.run_id == run_id
        ):
            # Only a pending attempt is reclaimable. A concurrent launch wins
            # atomically against discard, and an expired owner cannot launch later.
            await self.discard_resume(request, existing.attempt_id)
            existing = None
        if existing is None:
            existing = await self._idempotency.get_by_interrupt(
                session_key, request.interrupt_id, request.actor_id
            )
        if existing is not None:
            return await self._replay_resume(request, existing)
        config = self._resume_config(request)
        snapshot = await self._graph.aget_state(config)
        if not snapshot.interrupts:
            raise InterruptNotPending(session_key)
        value = snapshot.interrupts[0].value or {}
        if value.get("interrupt_id") != request.interrupt_id:
            raise InterruptNotPending(request.interrupt_id)
        attempt_id = str(Uuid7.new())
        receipt = await self._idempotency.put_if_absent(
            session_key,
            request.idempotency_key,
            ResumeReceipt(
                run_id=run_id,
                interrupt_id=request.interrupt_id,
                actor_id=request.actor_id,
                fingerprint=fingerprint,
                attempt_id=attempt_id,
                reserved_at=time.time(),
            ),
        )
        if receipt.attempt_id != attempt_id:
            return await self._replay_resume(request, receipt)
        try:
            await self._archive_resume(request, run_id, snapshot.values)
        except (Exception, asyncio.CancelledError):
            await self.discard_resume(request, attempt_id)
            raise
        return ResumeReservation(receipt.run_id, acquired=True, attempt_id=attempt_id)

    async def _archive_resume(
        self, request: RuntimeResumeRequest, run_id: str, values: dict[str, Any]
    ) -> None:
        if request.confirmation is not None:
            confirmation = request.confirmation
            event_type = (
                "interrupt.rejected"
                if request.response.action.value == "reject"
                else "interrupt.confirmed"
            )
            archive_state = dict(values)
            archive_state.update(
                {
                    "session_id": str(request.session_id),
                    "tenant_id": str(request.tenant_id),
                    "user_id": str(confirmation.decided_by),
                    "run_id": run_id,
                    "actor_kind": request.actor_kind,
                    "actor_id": request.actor_id,
                }
            )
            await self._archive.append(
                archive_state,
                event_type,
                {
                    "interrupt_id": request.interrupt_id,
                    "idempotency_key": request.idempotency_key,
                    "response": request.response.model_dump(mode="json"),
                    "confirmation_id": str(confirmation.confirmation_id),
                    "confirmation_version": confirmation.confirmation_version,
                    "resolved_version": confirmation.resolved_version,
                    "actor_kind": request.actor_kind,
                    "actor_id": request.actor_id,
                    "execution_id": request.execution_id,
                    "run_id": confirmation.original_run_id,
                    "resume_run_id": run_id,
                    "decided_by": str(confirmation.decided_by),
                    "tool_call_ids": confirmation.tool_call_ids,
                },
                correlation_id=request.interrupt_id,
                record_id=uuid5(
                    request.session_id, f"confirmation:{confirmation.confirmation_id}:{run_id}"
                ),
            )

    async def launch_resume(self, request: RuntimeResumeRequest, attempt_id: str) -> None:
        await self._idempotency.launch(
            str(request.session_id), request.idempotency_key, request.actor_id, attempt_id
        )

    async def discard_resume(self, request: RuntimeResumeRequest, attempt_id: str) -> None:
        await self._idempotency.discard(
            str(request.session_id), request.idempotency_key, request.actor_id, attempt_id
        )

    async def execute_resume(
        self, request: RuntimeResumeRequest, run_id: str, *, goal: GoalSnapshot | None = None,
        refresh_goal: bool = False,
    ) -> None:
        session_id = request.session_id
        config = self._resume_config(request)
        completed = await self._execute_turn(
            Command(
                resume=request.response.model_dump(mode="json"),
                update={
                    "request_id": request.request_id, "run_id": run_id,
                    **({"goal": goal} if refresh_goal or goal is not None else {}),
                },
            ),
            config,
            session_id,
            request.tenant_id,
            run_id,
        )
        if not completed:
            await self.finish_ignored(
                session_id, request.tenant_id, run_id, self._request_actor(request)
            )

    async def resume(self, request: RuntimeResumeRequest, run_id: str) -> str:
        accepted = await self.begin_resume(request, run_id)
        if not accepted.acquired:
            return accepted.run_id
        await self.launch_resume(request, accepted.attempt_id)
        await self.execute_resume(request, run_id)
        return run_id
