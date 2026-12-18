from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command
from sextans_contracts import (
    ErrorCode,
    InterruptRequestedData,
    PendingReviewItem,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEventType,
)

from runtime_app.events import EventWriter
from runtime_app.gate.idempotency import (
    IdempotencyStore,
    InMemoryIdempotencyStore,
    ResumeReceipt,
)
from runtime_app.gate.model import InterruptNotPending
from runtime_app.graph import AgentState
from runtime_app.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)


class RunOrchestrator:
    """Runs one turn of the ReAct graph and emits runtime events to Redis Streams."""

    def __init__(
        self,
        graph: Any,
        events: EventWriter,
        idempotency: IdempotencyStore | None = None,
        skills: SkillRegistry | None = None,
    ) -> None:
        self._graph = graph
        self._events = events
        self._idempotency = idempotency or InMemoryIdempotencyStore()
        self._skills = skills or SkillRegistry.default()

    @staticmethod
    def _text_of(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in content
            )
        return str(content)

    @staticmethod
    def _config(session_id: UUID) -> dict[str, Any]:
        return {"configurable": {"thread_id": str(session_id)}}

    async def _stream(
        self, graph_input: Any, config: dict[str, Any], session_id: UUID, run_id: str
    ) -> str:
        streamed = ""
        async for chunk, metadata in self._graph.astream(
            graph_input, config=config, stream_mode="messages"
        ):
            if metadata.get("langgraph_node") != "agent":
                continue
            text = self._text_of(chunk.content)
            if not text:
                continue
            streamed += text
            await self._events.emit(
                session_id,
                SSEEventType.MESSAGE_DELTA,
                {"run_id": run_id, "delta": text},
            )
        return streamed

    async def _finish(
        self,
        session_id: UUID,
        tenant_id: UUID,
        run_id: str,
        streamed: str,
        config: dict[str, Any],
    ) -> bool:
        snapshot = await self._graph.aget_state(config)
        if snapshot.interrupts:
            value = snapshot.interrupts[0].value or {}
            requested = InterruptRequestedData(
                tenant_id=str(tenant_id),
                run_id=run_id,
                interrupt_id=str(value.get("interrupt_id", "")),
                reviews=[
                    PendingReviewItem(**item) for item in value.get("reviews", [])
                ],
            )
            await self._events.emit(
                session_id,
                SSEEventType.INTERRUPT_REQUESTED,
                requested.model_dump(mode="json"),
            )
            await self._events.emit(
                session_id,
                SSEEventType.SESSION_STATUS,
                {"run_id": run_id, "status": "interrupted"},
            )
            return True
        final_text = streamed
        for message in reversed(snapshot.values.get("messages", [])):
            if isinstance(message, AIMessage) and not message.tool_calls:
                final_text = self._text_of(message.content)
                break
        await self._events.emit(
            session_id,
            SSEEventType.MESSAGE_COMPLETED,
            {
                "run_id": run_id,
                "tenant_id": str(tenant_id),
                "role": "assistant",
                "content": [{"type": "text", "text": final_text}],
            },
        )
        await self._events.emit(session_id, SSEEventType.RUN_COMPLETED, {"run_id": run_id})
        return False

    async def run(self, request: RuntimeRunRequest, run_id: str) -> None:
        session_id = request.session_id
        config = self._config(session_id)
        active_skills = list(request.active_skills) or list(
            self._skills.default_for_stage(request.stage)
        )
        user_text = "".join(block.text for block in request.message.content)
        state: AgentState = {
            "messages": [HumanMessage(content=user_text)],
            "session_id": str(session_id),
            "stage": request.stage,
            "tenant_id": str(request.tenant_id),
            "user_id": str(request.user_id),
            "active_skills": active_skills,
            "review_mode": request.review_mode.value,
            "tool_call_times": [],
            "request_id": request.request_id,
        }
        try:
            streamed = await self._stream(state, config, session_id, run_id)
            await self._finish(session_id, request.tenant_id, run_id, streamed, config)
        except Exception:
            logger.exception("run %s failed for session %s", run_id, session_id)
            await self._events.emit(
                session_id,
                SSEEventType.ERROR,
                {"run_id": run_id, "code": ErrorCode.INTERNAL.value, "message": "run failed"},
            )

    async def begin_resume(self, request: RuntimeResumeRequest, run_id: str) -> str:
        """Reserve an idempotency key for a resume; returns the run id that owns it."""
        session_id = request.session_id
        session_key = str(session_id)
        existing = await self._idempotency.get(session_key, request.idempotency_key)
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

    async def execute_resume(self, request: RuntimeResumeRequest, run_id: str) -> None:
        session_id = request.session_id
        session_key = str(session_id)
        config = self._config(session_id)
        try:
            streamed = await self._stream(
                Command(
                    resume=request.response.model_dump(mode="json"),
                    update={"request_id": request.request_id},
                ),
                config,
                session_id,
                run_id,
            )
            await self._finish(session_id, request.tenant_id, run_id, streamed, config)
        except Exception:
            await self._idempotency.discard(session_key, request.idempotency_key)
            logger.exception("resume %s failed for session %s", run_id, session_id)
            await self._events.emit(
                session_id,
                SSEEventType.ERROR,
                {"run_id": run_id, "code": ErrorCode.INTERNAL.value, "message": "run failed"},
            )

    async def resume(self, request: RuntimeResumeRequest, run_id: str) -> str:
        accepted = await self.begin_resume(request, run_id)
        if accepted != run_id:
            return accepted
        await self.execute_resume(request, run_id)
        return run_id
