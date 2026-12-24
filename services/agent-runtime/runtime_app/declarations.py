from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sextans_contracts import (
    DeclarativeToolEvent,
    EventActor,
    EventEnvelope,
    MemoryIndexSuggestion,
    SSEEventType,
    ToolResultEnvelope,
)

from runtime_app.archive.capture import ArchiveCapture
from runtime_app.archive.model import ArchiveUnavailable
from runtime_app.declaration_store import InMemoryDeclarationReceiptStore
from runtime_app.events import EventWriter


class ToolResultReader:
    """Reads the opt-in envelope without changing legacy tool results."""

    @staticmethod
    def read(payload: Any) -> ToolResultEnvelope | None:
        if not isinstance(payload, dict) or payload.get("schema_version") != "mcp.tool-result.v1":
            return None
        clean = dict(payload)
        declarations = []
        for value in clean.get("declarations", []):
            if isinstance(value, dict):
                value = {
                    key: item
                    for key, item in value.items()
                    if key
                    not in {
                        "tenant_id",
                        "user_id",
                        "research_task_id",
                        "session_id",
                        "actor",
                        "actor_id",
                        "actor_kind",
                        "causal_id",
                        "correlation_id",
                        "event_id",
                        "raw_record_refs",
                    }
                }
            declarations.append(value)
        clean["declarations"] = declarations
        return ToolResultEnvelope.model_validate(clean)


class DeclarationHint:
    @staticmethod
    def present(event: EventEnvelope, raw_refs: list[str]) -> dict[str, Any]:
        declaration = event.payload["declaration"]
        return {
            "event_id": event.event_id,
            "type": event.type,
            "state": "pending",
            "suggestion_id": declaration.get("suggestion_id"),
            "reason": declaration.get("reason", ""),
            "summary": declaration.get("summary", ""),
            "tags": declaration.get("tags", []),
            "operation": event.payload["operation"],
            "raw_record_refs": raw_refs,
            "acceptance": (
                "如值得保留，仅调用 memory_index_create，idempotency_key 使用 "
                "memory-suggestion:<suggestion_id>；否则可调用 memory_index_ignore 忽略"
            ),
        }


class DeclarationIdentity:
    @staticmethod
    def event(
        state: dict[str, Any],
        decision: dict[str, Any],
        declaration: DeclarativeToolEvent,
    ) -> EventEnvelope:
        seed = f"{state['session_id']}:{decision['tool_call_id']}"
        if isinstance(declaration, MemoryIndexSuggestion):
            identity = declaration.suggestion_id or uuid5(NAMESPACE_URL, f"sextans:memory:{seed}")
            declaration = declaration.model_copy(update={"suggestion_id": identity})
        else:
            identity = declaration.declaration_id or uuid5(
                NAMESPACE_URL, f"sextans:declaration:{seed}"
            )
            declaration = declaration.model_copy(update={"declaration_id": identity})
        event_id = f"declaration:{state['session_id']}:{identity}"
        payload = declaration.model_dump(mode="json", exclude={"operation"})
        payload.update(
            {
                "tenant_id": str(state["tenant_id"]),
                "user_id": str(state["user_id"]),
                "research_task_id": str(state["session_id"]),
                "actor_kind": str(state.get("actor_kind", "main_assistant")),
                "actor_id": str(state.get("actor_id", "main")),
                "causal_id": str(state.get("run_id") or state.get("request_id", "")),
                "correlation_id": str(decision["tool_call_id"]),
            }
        )
        return EventEnvelope(
            event_id=event_id,
            research_task_id=UUID(str(state["session_id"])),
            actor=EventActor(
                kind=str(state.get("actor_kind", "main_assistant")),
                id=str(state.get("actor_id", "main")),
            ),
            sequence=1,
            causal_id=str(state.get("run_id") or state.get("request_id", "")),
            correlation_id=str(decision["tool_call_id"]),
            occurred_at=datetime.now(UTC),
            type=declaration.type,
            payload={
                "declaration": payload,
                "operation": {
                    "tool_name": decision["tool_name"],
                    "tool_call_id": decision["tool_call_id"],
                    "mcp_server": decision["mcp_server"],
                },
            },
        )


class McpDeclarationPublisher:
    """Normalizes declarations outside ReAct; MCP never supplies trusted identity."""

    def __init__(
        self, events: EventWriter, archive: ArchiveCapture, *, decisions: Any | None = None
    ) -> None:
        self._events = events
        self._archive = archive
        self._decisions = decisions or InMemoryDeclarationReceiptStore()

    async def accepted(self, state: dict[str, Any], decision: dict[str, Any]) -> None:
        key = str(decision["args"].get("idempotency_key", ""))
        if not key.startswith("memory-suggestion:"):
            return
        await self.decide(state, decision, "accepted")

    async def decide(self, state: dict[str, Any], decision: dict[str, Any], outcome: str) -> None:
        key = str(decision["args"].get("idempotency_key", ""))
        suggestion_id = key.split(":", 1)[1] if ":" in key else ""
        if not suggestion_id:
            return
        decision_id = f"decision:{state['session_id']}:{suggestion_id}"
        event = EventEnvelope(
            event_id=decision_id,
            research_task_id=UUID(str(state["session_id"])),
            actor=EventActor(
                kind=str(state.get("actor_kind", "main_assistant")),
                id=str(state.get("actor_id", "main")),
            ),
            sequence=1,
            causal_id=f"declaration:{state['session_id']}:{suggestion_id}",
            correlation_id=str(decision["tool_call_id"]),
            occurred_at=datetime.now(UTC),
            type="memory.index.decided",
            payload={
                "tenant_id": str(state["tenant_id"]),
                "user_id": str(state["user_id"]),
                "suggestion_id": suggestion_id,
                "state": outcome,
                "operation": {
                    "tool_name": decision["tool_name"],
                    "tool_call_id": decision["tool_call_id"],
                },
            },
        )
        archived = await self._archive.append(
            state,
            "mcp.declaration.decision",
            event.model_dump(mode="json"),
            correlation_id=event.correlation_id,
        )
        if archived is None:
            raise ArchiveUnavailable("decision archive barrier is not configured")
        claimed = await self._decisions.claim(
            decision_id,
            UUID(str(state["session_id"])),
            str(state.get("actor_id", "main")),
            {"suggestion_id": suggestion_id, "state": outcome},
        )
        if not claimed:
            return
        await self._events.emit(
            event.research_task_id,
            SSEEventType.MEMORY_INDEX_DECIDED,
            {
                **event.payload,
                "event_id": event.event_id,
                "research_task_id": str(event.research_task_id),
                "actor": event.actor.model_dump(mode="json"),
                "causal_id": event.causal_id,
                "correlation_id": event.correlation_id,
                "event": event.model_dump(mode="json"),
            },
        )

    async def publish(
        self,
        state: dict[str, Any],
        decision: dict[str, Any],
        envelope: ToolResultEnvelope | None,
        raw_result_id: UUID,
        raw_intent_id: UUID,
    ) -> list[dict[str, Any]]:
        if envelope is None:
            return []
        hints = []
        for declaration in envelope.declarations:
            event = DeclarationIdentity.event(state, decision, declaration)
            source_refs = [str(raw_intent_id), str(raw_result_id)]
            archived = await self._archive.append(
                state,
                "mcp.declaration",
                {
                    "event": event.model_dump(mode="json"),
                    "state": "pending",
                    "raw_result_ref": str(raw_result_id),
                },
                correlation_id=event.correlation_id,
                references=[raw_intent_id, raw_result_id],
            )
            if archived is None:
                raise ArchiveUnavailable("declaration archive barrier is not configured")
            raw_refs = [*source_refs, str(archived.record_id)]
            if isinstance(declaration, MemoryIndexSuggestion):
                hint = DeclarationHint.present(event, raw_refs)
                event_type = SSEEventType.MEMORY_INDEX_SUGGESTED
            else:
                hint = {
                    "event_id": event.event_id,
                    "type": event.type,
                    "declaration": event.payload["declaration"],
                    "operation": event.payload["operation"],
                    "raw_record_refs": raw_refs,
                }
                event_type = SSEEventType.MCP_DECLARATION
            claimed = await self._decisions.claim(
                event.event_id, event.research_task_id, event.actor.id, event.payload
            )
            if not claimed:
                continue
            await self._events.emit(
                event.research_task_id,
                event_type,
                {
                    **hint,
                    "tenant_id": str(state["tenant_id"]),
                    "user_id": str(state["user_id"]),
                    "research_task_id": str(event.research_task_id),
                    "actor": event.actor.model_dump(mode="json"),
                    "causal_id": event.causal_id,
                    "correlation_id": event.correlation_id,
                    "event": event.model_dump(mode="json"),
                },
            )
            hints.append(hint)
        return hints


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
            "tool_name": "memory_index_ignore",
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
