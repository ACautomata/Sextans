from __future__ import annotations

from typing import Any
from uuid import UUID

from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.model import ArchiveUnavailable
from runtime.app.declarations.publisher import McpDeclarationPublisher
from runtime.app.declarations.reader import ToolResultReader
from runtime.app.memory import names


class AsyncDeclarationConverter:
    """Shared outer-adapter conversion for completions outside the graph."""

    def __init__(self, archive: ArchiveCapture, receipts: Any | None = None) -> None:
        self._archive = archive
        self._receipts = receipts

    async def convert(
        self,
        state: dict[str, Any],
        tool_call_id: str,
        tool_name: str,
        payload: Any,
    ) -> dict[str, Any]:
        envelope = ToolResultReader.read(payload)
        if envelope is None:
            return {"payload": payload, "hints": []}
        records = await self._archive.list_records(UUID(str(state["session_id"])))
        intent = next(
            (
                item
                for item in reversed(records)
                if item.kind == "tool.call"
                and isinstance(item.payload, dict)
                and item.payload.get("tool_call_id") == tool_call_id
            ),
            None,
        )
        archived = await self._archive.append(
            state,
            "tool.result",
            {
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "output": payload,
                "status": "success",
                "async_completion": True,
            },
            correlation_id=tool_call_id,
            references=[intent.id] if intent is not None else [],
        )
        if archived is None:
            raise ArchiveUnavailable("async result archive barrier is not configured")
        captured = CapturingEventWriter()
        declarations = McpDeclarationPublisher(captured, self._archive, decisions=self._receipts)
        hints = await declarations.publish(
            state,
            {
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "mcp_server": "mcp",
            },
            envelope,
            archived.record_id,
            intent.id if intent is not None else archived.record_id,
        )
        return {"payload": envelope.data, "hints": hints, "events": captured.items}


class CapturingEventWriter:
    def __init__(self) -> None:
        self.items = []

    async def emit(self, session_id, event_type, data) -> str:
        self.items.append((event_type, data))
        return ""


class SuggestionDecisionTool:
    """Records an agent's explicit ignore decision; never creates a memory index."""

    def __init__(self, publisher: McpDeclarationPublisher) -> None:
        self._publisher = publisher

    async def invoke(self, args: dict[str, Any], context: Any) -> dict[str, Any]:
        suggestion_id = str(args.get("suggestion_id", ""))
        if not suggestion_id:
            return {"ok": False, "error": {"code": "INVALID_INPUT", "message": "缺少建议标识"}}
        state = {
            "session_id": context.session_id,
            "tenant_id": context.tenant_id,
            "user_id": context.user_id,
            "request_id": context.request_id,
            "run_id": context.request_id,
            "actor_kind": context.actor_kind,
            "actor_id": context.actor_id,
        }
        decision = {
            "tool_name": names.MEMORY_INDEX_IGNORE,
            "tool_call_id": context.tool_call_id,
            "args": {"idempotency_key": f"ignore-suggestion:{suggestion_id}"},
        }
        await self._publisher.decide(state, decision, "ignored")
        return {
            "ok": True,
            "suggestion_id": suggestion_id,
            "state": "ignored",
            "index_created": False,
        }
