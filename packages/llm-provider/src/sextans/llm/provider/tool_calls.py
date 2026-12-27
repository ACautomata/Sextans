from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sextans.llm.provider.messages import ToolCall


@dataclass(frozen=True)
class ToolCallFragment:
    """One streamed fragment of a tool call being assembled by index."""

    index: int
    id: str | None = None
    name: str | None = None
    arguments: str = ""


@dataclass
class ToolCallAccumulator:
    """Mutable slot that accumulates streamed fragments of one tool call by index."""

    id: str = ""
    name: str = ""
    arguments: str = ""

    def merge(self, fragment: ToolCallFragment) -> None:
        if fragment.id and not self.id:
            self.id = fragment.id
        if fragment.name and not self.name:
            self.name = fragment.name
        if fragment.arguments:
            self.arguments += fragment.arguments

    def to_tool_call(self, index: int) -> ToolCall | None:
        if not self.name:
            return None
        return ToolCall(
            id=self.id or f"call-{index + 1}",
            name=self.name,
            arguments=self.arguments or "{}",
        )


class ToolCallAssembly:
    """Assembles accumulated tool-call slots into final ToolCall values."""

    def by_index(self, pending: Mapping[int, ToolCallAccumulator]) -> tuple[ToolCall, ...]:
        calls: list[ToolCall] = []
        for index in sorted(pending):
            call = pending[index].to_tool_call(index)
            if call is not None:
                calls.append(call)
        return tuple(calls)

    def in_order(self, pending: Mapping[str, ToolCallAccumulator]) -> tuple[ToolCall, ...]:
        calls: list[ToolCall] = []
        for index, slot in enumerate(pending.values()):
            call = slot.to_tool_call(index)
            if call is not None:
                calls.append(call)
        return tuple(calls)


class ToolCallArguments:
    """JSON value/string conversions for tool-call arguments across protocols."""

    def text(self, arguments: Any) -> str:
        if isinstance(arguments, dict):
            return json.dumps(arguments, ensure_ascii=False)
        if isinstance(arguments, str):
            return arguments
        return ""

    def mapping(self, arguments: str) -> dict[str, Any]:
        try:
            parsed = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
