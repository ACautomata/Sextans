from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage
from sextans.contracts import SSEEventType


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class ToolCallFixtures:
    def create(self, name: str, args: dict[str, Any], call_id: str) -> AIMessage:
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


tool_calls = ToolCallFixtures()
