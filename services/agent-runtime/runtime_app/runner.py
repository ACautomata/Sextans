from __future__ import annotations

import logging
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage
from sextans_contracts import ErrorCode, RuntimeRunRequest, SSEEventType

from runtime_app.events import EventWriter
from runtime_app.graph import AgentState

logger = logging.getLogger(__name__)


class RunOrchestrator:
    """Runs one turn of the ReAct graph and emits runtime events to Redis Streams."""

    def __init__(self, graph: Any, events: EventWriter) -> None:
        self._graph = graph
        self._events = events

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

    async def run(self, request: RuntimeRunRequest, run_id: str) -> None:
        session_id = request.session_id
        config = {"configurable": {"thread_id": str(session_id)}}
        user_text = "".join(block.text for block in request.message.content)
        state: AgentState = {
            "messages": [HumanMessage(content=user_text)],
            "stage": request.stage,
            "tenant_id": str(request.tenant_id),
            "user_id": str(request.user_id),
            "active_skills": [],
        }
        try:
            streamed = ""
            async for chunk, metadata in self._graph.astream(
                state, config=config, stream_mode="messages"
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
            snapshot = await self._graph.aget_state(config)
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
                    "tenant_id": str(request.tenant_id),
                    "role": "assistant",
                    "content": [{"type": "text", "text": final_text}],
                },
            )
            await self._events.emit(session_id, SSEEventType.RUN_COMPLETED, {"run_id": run_id})
        except Exception:
            logger.exception("run %s failed for session %s", run_id, session_id)
            await self._events.emit(
                session_id,
                SSEEventType.ERROR,
                {"run_id": run_id, "code": ErrorCode.INTERNAL.value, "message": "run failed"},
            )
