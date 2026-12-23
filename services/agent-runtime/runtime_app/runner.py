from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command
from sextans_contracts import (
    ErrorCode,
    HandoffConfirmedEvent,
    InterruptRequestedData,
    MessageCompletedData,
    MessageStatus,
    PendingReviewItem,
    RunCompletedData,
    RunState,
    RunStatus,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SessionStatusData,
    SSEEventType,
)

from runtime_app.archive.capture import ArchiveCapture
from runtime_app.archive.model import ArchiveUnavailable
from runtime_app.archive.repository import ArchiveRecorder
from runtime_app.events import EventWriter
from runtime_app.gate.idempotency import (
    IdempotencyStore,
    InMemoryIdempotencyStore,
    ResumeReceipt,
)
from runtime_app.gate.model import InterruptNotPending
from runtime_app.graph import AgentState
from runtime_app.handoff.consumer import HandoffInitializationError
from runtime_app.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)


@dataclass
class StreamedReply:
    """Accumulates streamed assistant text so a cancelled run can persist its partial output."""

    text: str = ""


class RunOrchestrator:
    """Runs one turn of the ReAct graph and emits runtime events to Redis Streams."""

    def __init__(
        self,
        graph: Any,
        events: EventWriter,
        idempotency: IdempotencyStore | None = None,
        skills: SkillRegistry | None = None,
        run_timeout_seconds: float = 300.0,
        archive: ArchiveRecorder | None = None,
    ) -> None:
        self._graph = graph
        self._events = events
        self._idempotency = idempotency or InMemoryIdempotencyStore()
        self._skills = skills or SkillRegistry.default()
        self._run_timeout_seconds = run_timeout_seconds
        self._archive = ArchiveCapture(archive)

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
    def _config(session_id: UUID) -> dict[str, Any]:
        return {"configurable": {"thread_id": str(session_id)}}

    async def _stream(
        self,
        graph_input: Any,
        config: dict[str, Any],
        session_id: UUID,
        run_id: str,
        reply: StreamedReply,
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
                {"run_id": run_id, "delta": text},
            )

    async def _emit_status(
        self, session_id: UUID, tenant_id: UUID, run_id: str, state: RunState
    ) -> None:
        await self._events.emit(
            session_id,
            SSEEventType.SESSION_STATUS,
            SessionStatusData(tenant_id=str(tenant_id), run_id=run_id, status=state).model_dump(
                mode="json"
            ),
        )

    async def _emit_run_completed(self, session_id: UUID, run_id: str, status: RunStatus) -> None:
        await self._events.emit(
            session_id,
            SSEEventType.RUN_COMPLETED,
            RunCompletedData(run_id=run_id, status=status).model_dump(mode="json"),
        )

    async def _emit_message_completed(
        self,
        session_id: UUID,
        tenant_id: UUID,
        run_id: str,
        text: str,
        status: MessageStatus,
    ) -> None:
        await self._events.emit(
            session_id,
            SSEEventType.MESSAGE_COMPLETED,
            MessageCompletedData(
                run_id=run_id,
                tenant_id=str(tenant_id),
                content=[{"type": "text", "text": text}],
                status=status,
            ).model_dump(mode="json"),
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
        if snapshot.interrupts:
            value = snapshot.interrupts[0].value or {}
            requested = InterruptRequestedData(
                tenant_id=str(tenant_id),
                run_id=run_id,
                interrupt_id=str(value.get("interrupt_id", "")),
                reviews=[PendingReviewItem(**item) for item in value.get("reviews", [])],
            )
            # Mark the session interrupted before advertising the pending gate so a
            # confirmation arriving right after the card is shown can claim the session.
            await self._emit_status(session_id, tenant_id, run_id, RunState.INTERRUPTED)
            await self._events.emit(
                session_id,
                SSEEventType.INTERRUPT_REQUESTED,
                requested.model_dump(mode="json"),
            )
            return True
        final_text = streamed
        for message in reversed(snapshot.values.get("messages", [])):
            if isinstance(message, AIMessage) and not message.tool_calls:
                final_text = self._text_of(message.content)
                break
        archive_state = dict(graph_input) if isinstance(graph_input, dict) else {}
        archive_state.update(
            {
                "session_id": str(session_id),
                "tenant_id": str(tenant_id),
                "run_id": run_id,
                "messages": snapshot.values.get("messages", []),
            }
        )
        await self._archive.ensure_messages(archive_state)
        await self._archive.append(
            archive_state,
            "run.completed",
            {
                "status": "completed",
                "final_text": final_text,
            },
        )
        await self._emit_message_completed(
            session_id, tenant_id, run_id, final_text, MessageStatus.COMPLETED
        )
        await self._emit_status(session_id, tenant_id, run_id, RunState.IDLE)
        await self._emit_run_completed(session_id, run_id, RunStatus.COMPLETED)
        return False

    async def _emit_error(
        self,
        session_id: UUID,
        tenant_id: UUID,
        run_id: str,
        code: ErrorCode,
        message: str,
        *,
        archive_failed: bool = False,
    ) -> None:
        await self._events.emit(
            session_id,
            SSEEventType.ERROR,
            {
                "run_id": run_id,
                "tenant_id": str(tenant_id),
                "code": code.value,
                "message": message,
            },
        )
        await self._emit_status(
            session_id,
            tenant_id,
            run_id,
            RunState.ARCHIVE_FAILED if archive_failed else RunState.IDLE,
        )
        await self._emit_run_completed(session_id, run_id, RunStatus.ERROR)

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
        self, session_id: UUID, tenant_id: UUID, run_id: str, reply: StreamedReply
    ) -> None:
        if reply.text.strip():
            await self._emit_message_completed(
                session_id, tenant_id, run_id, reply.text, MessageStatus.CANCELLED
            )
        await self._emit_status(session_id, tenant_id, run_id, RunState.IDLE)
        await self._emit_run_completed(session_id, run_id, RunStatus.CANCELLED)

    async def _execute_turn(
        self,
        graph_input: Any,
        config: dict[str, Any],
        session_id: UUID,
        tenant_id: UUID,
        run_id: str,
    ) -> bool:
        reply = StreamedReply()
        await self._emit_status(session_id, tenant_id, run_id, RunState.RUNNING)
        try:
            await asyncio.wait_for(
                self._stream(graph_input, config, session_id, run_id, reply),
                timeout=self._run_timeout_seconds,
            )
            await self._finish(session_id, tenant_id, run_id, reply.text, config, graph_input)
            return True
        except asyncio.CancelledError:
            await self._emit_cancelled(session_id, tenant_id, run_id, reply)
            raise
        except TimeoutError:
            logger.warning("run %s timed out for session %s", run_id, session_id)
            await self._emit_error(
                session_id, tenant_id, run_id, ErrorCode.TIMEOUT, "回复生成超时，请重试"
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
            )
            return False
        except Exception:
            logger.exception("run %s failed for session %s", run_id, session_id)
            await self._emit_error(
                session_id, tenant_id, run_id, ErrorCode.INTERNAL, "回复生成失败，请重试"
            )
            return False

    async def _checkpoint_values(self, config: dict[str, Any]) -> dict[str, Any]:
        snapshot = await self._graph.aget_state(config)
        return snapshot.values or {}

    async def _existing_active_skills(self, config: dict[str, Any]) -> list[str] | None:
        values = await self._checkpoint_values(config)
        if "active_skills" not in values:
            return None
        return list(values["active_skills"])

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

    async def run(self, request: RuntimeRunRequest, run_id: str) -> None:
        session_id = request.session_id
        config = self._config(session_id)
        active_skills = await self._run_active_skills(request, config)
        previous = await self._checkpoint_values(config)
        user_text = "".join(block.text for block in request.message.content)
        state: AgentState = {
            "messages": [HumanMessage(content=user_text)],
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
            "role": request.role or "",
        }
        state["run_id"] = run_id
        await self._archive.append(state, "user.input", request.message.model_dump(mode="json"))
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
        }
        if not resume_existing:
            state["messages"] = [HumanMessage(content=event.prompt)]
        completed = await self._execute_turn(
            state, config, session_id, UUID(event.tenant_id), run_id
        )
        if not completed:
            raise HandoffInitializationError("downstream first turn failed")

    async def begin_resume(self, request: RuntimeResumeRequest, run_id: str) -> str:
        """Reserve a resume for an interrupt; returns the run id that owns it."""
        session_id = request.session_id
        session_key = str(session_id)
        existing = await self._idempotency.get(session_key, request.idempotency_key)
        if existing is not None:
            return existing.run_id
        existing = await self._idempotency.get_by_interrupt(session_key, request.interrupt_id)
        if existing is not None:
            return existing.run_id
        config = self._config(session_id)
        snapshot = await self._graph.aget_state(config)
        if not snapshot.interrupts:
            raise InterruptNotPending(session_key)
        value = snapshot.interrupts[0].value or {}
        if value.get("interrupt_id") != request.interrupt_id:
            raise InterruptNotPending(request.interrupt_id)
        receipt = await self._idempotency.put_if_absent(
            session_key,
            request.idempotency_key,
            ResumeReceipt(run_id=run_id, interrupt_id=request.interrupt_id),
        )
        return receipt.run_id

    async def discard_resume(self, request: RuntimeResumeRequest) -> None:
        await self._idempotency.discard(str(request.session_id), request.idempotency_key)

    async def execute_resume(self, request: RuntimeResumeRequest, run_id: str) -> None:
        session_id = request.session_id
        config = self._config(session_id)
        completed = await self._execute_turn(
            Command(
                resume=request.response.model_dump(mode="json"),
                update={"request_id": request.request_id},
            ),
            config,
            session_id,
            request.tenant_id,
            run_id,
        )
        if not completed:
            await self._idempotency.discard(str(session_id), request.idempotency_key)

    async def resume(self, request: RuntimeResumeRequest, run_id: str) -> str:
        accepted = await self.begin_resume(request, run_id)
        if accepted != run_id:
            return accepted
        await self.execute_resume(request, run_id)
        return run_id
