from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, ToolMessage


class MessageText:
    """The plain text carried by a chat message, across string and block content."""

    def __init__(self, content: Any) -> None:
        self._value = self._extract(content)

    @property
    def value(self) -> str:
        return self._value

    @staticmethod
    def _extract(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in content
            )
        return str(content)


@dataclass(frozen=True)
class ToolCallTurn:
    """A sanitized assistant head and the positions of its paired tool results."""

    head: AnyMessage
    result_indices: tuple[int, ...] = ()


class ToolCallPairing:
    """Pairs assistant tool calls with their tool results and strips orphaned calls.

    A group starts with one non-tool message followed by the tool results accepted
    for it. Unmatched and duplicate tool calls are removed from the assistant head,
    invalid tool calls are never kept, and only the first result for each accepted
    call id is retained.
    """

    @staticmethod
    def interrupted_results(
        messages: Sequence[AnyMessage], waits: Sequence[dict]
    ) -> list[ToolMessage]:
        """Close only unanswered calls in the trailing turn before appending new input."""
        answered = {wait.get("tool_call_id") for wait in waits}
        results = []
        for message in reversed(messages):
            if isinstance(message, ToolMessage):
                answered.add(message.tool_call_id)
                continue
            if isinstance(message, AIMessage):
                for call in message.tool_calls:
                    call_id = call.get("id")
                    if call_id and call_id not in answered:
                        answered.add(call_id)
                        results.append(ToolMessage(
                            tool_call_id=call_id, name=call["name"], status="error",
                            content='{"ok":false,"error":"interrupted","outcome":"unknown"}',
                        ))
            break
        return results

    def accepts_tool_result(self, head: AnyMessage, message: ToolMessage) -> bool:
        if not isinstance(head, AIMessage) or not head.tool_calls:
            return False
        if not message.tool_call_id:
            return False
        return any(call.get("id") == message.tool_call_id for call in head.tool_calls)

    def pair(
        self,
        group: Sequence[AnyMessage],
        *,
        keep_unanswered_text: bool = False,
    ) -> ToolCallTurn | None:
        """Return the sanitized head and result indices, or None when the group is dropped.

        With ``keep_unanswered_text`` an assistant message whose tool calls have no
        paired results is kept when it still carries text; otherwise it is dropped.
        """
        head = group[0]
        tail = group[1:]
        if not isinstance(head, AIMessage):
            return ToolCallTurn(head=head, result_indices=tuple(range(len(tail))))
        message = head
        updates: dict[str, Any] = {}
        if message.invalid_tool_calls:
            updates["invalid_tool_calls"] = []
        if "tool_calls" in message.additional_kwargs:
            additional_kwargs = dict(message.additional_kwargs)
            additional_kwargs.pop("tool_calls", None)
            updates["additional_kwargs"] = additional_kwargs
        if updates:
            message = message.model_copy(update=updates)
        if not message.tool_calls:
            return ToolCallTurn(head=message, result_indices=tuple(range(len(tail))))
        results: dict[str, int] = {}
        for index, item in enumerate(tail):
            if (
                isinstance(item, ToolMessage)
                and item.tool_call_id
                and item.tool_call_id not in results
            ):
                results[item.tool_call_id] = index
        calls: list[dict[str, Any]] = []
        accepted: set[str] = set()
        for call in message.tool_calls:
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id or call_id in accepted:
                continue
            if call_id not in results:
                continue
            accepted.add(call_id)
            calls.append(call)
        if not calls:
            if keep_unanswered_text and MessageText(message.content).value.strip():
                return ToolCallTurn(
                    head=message.model_copy(
                        update={"tool_calls": [], "invalid_tool_calls": []}
                    )
                )
            return None
        if calls != list(message.tool_calls):
            message = message.model_copy(
                update={"tool_calls": calls, "invalid_tool_calls": []}
            )
        kept = tuple(
            index
            for index, item in enumerate(tail)
            if isinstance(item, ToolMessage)
            and item.tool_call_id in accepted
            and results.get(item.tool_call_id) == index
        )
        return ToolCallTurn(head=message, result_indices=kept)
