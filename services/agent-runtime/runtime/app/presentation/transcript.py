from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from runtime.app.presentation.model import PresentationContext
from runtime.app.skills.catalog import ToolCatalog


class PresentationTranscriptBuilder:
    """Builds transcript-aware classifier evidence from ReAct messages.

    User messages and developer (system) messages become authorization evidence.
    Assistant prose and hidden reasoning are stripped; only assistant tool calls
    and MCP tool results are kept, and MCP results stay isolated as untrusted
    factual evidence. Pure inner logic with no I/O.
    """

    def __init__(self, catalog: ToolCatalog | None = None) -> None:
        self._catalog = catalog or ToolCatalog.default()

    def enrich(self, context: PresentationContext, messages: Iterable[Any]) -> PresentationContext:
        user_messages: list[str] = []
        developer_messages: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        mcp_results: list[dict[str, Any]] = []
        for message in messages:
            kind = str(getattr(message, "type", "") or "")
            if kind == "human":
                text = self._text(getattr(message, "content", ""))
                if text.strip():
                    user_messages.append(text)
            elif kind == "system":
                text = self._text(getattr(message, "content", ""))
                if text.strip():
                    developer_messages.append(text)
            elif kind == "ai":
                for call in getattr(message, "tool_calls", None) or []:
                    if not isinstance(call, dict):
                        continue
                    tool_calls.append(
                        {
                            "tool_call_id": str(call.get("id") or ""),
                            "tool_name": str(call.get("name") or ""),
                            "args": call.get("args") or {},
                        }
                    )
            elif kind == "tool":
                tool_name = str(getattr(message, "name", "") or "")
                if self._catalog.is_mcp_tool(tool_name):
                    mcp_results.append(
                        {
                            "tool_call_id": str(getattr(message, "tool_call_id", "") or ""),
                            "tool_name": tool_name,
                            "content": self._text(getattr(message, "content", "")),
                        }
                    )
        return replace(
            context,
            user_messages=tuple(user_messages),
            developer_messages=tuple(developer_messages),
            tool_calls=tuple(tool_calls),
            mcp_results=tuple(mcp_results),
        )

    def _text(self, content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for part in content:
                if isinstance(part, dict):
                    parts.append(str(part.get("text") or ""))
                else:
                    parts.append(str(part))
            return "".join(parts)
        return "" if content is None else str(content)
