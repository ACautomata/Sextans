from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sextans.contracts import (
    DeclarativeToolEvent,
    EventActor,
    EventEnvelope,
    MemoryCardSuggestion,
    SSEEventType,
    ToolResultEnvelope,
)

from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.model import ArchiveUnavailable
from runtime.app.declarations.receipt_store import InMemoryDeclarationReceiptStore
from runtime.app.events import EventActorEnvelope, EventWriter


class DeclarationHints:
    """Builds the pending hint payload for a memory card suggestion declaration."""

    def present(self, event: EventEnvelope, raw_refs: list[str]) -> dict[str, Any]:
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
                "如值得保留，仅调用 memory_write 写入记忆卡片：key 使用 "
                "<suggestion_id>，refs 使用 raw_record_refs，idempotency_key 使用 "
                "memory-suggestion:<suggestion_id>；否则可调用 memory_index_ignore 忽略"
            ),
        }


class DeclarationIdentityBuilder:
    """Assigns canonical identities and builds declaration event envelopes."""

    def event(
        self,
        state: dict[str, Any],
        decision: dict[str, Any],
        declaration: DeclarativeToolEvent,
    ) -> EventEnvelope:
        seed = f"{state['session_id']}:{decision['tool_call_id']}"
        if isinstance(declaration, MemoryCardSuggestion):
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


DeclarationHint = DeclarationHints()
DeclarationIdentity = DeclarationIdentityBuilder()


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
            type="memory.card.decided",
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
            SSEEventType.MEMORY_CARD_DECIDED,
            EventActorEnvelope.apply(
                {
                    **event.payload,
                    "event_id": event.event_id,
                    "research_task_id": str(event.research_task_id),
                    "causal_id": event.causal_id,
                    "correlation_id": event.correlation_id,
                    "event": event.model_dump(mode="json"),
                },
                kind=event.actor.kind,
                actor_id=event.actor.id,
            ),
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
            if isinstance(declaration, MemoryCardSuggestion):
                hint = DeclarationHint.present(event, raw_refs)
                event_type = SSEEventType.MEMORY_CARD_SUGGESTED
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
                EventActorEnvelope.apply(
                    {
                        **hint,
                        "tenant_id": str(state["tenant_id"]),
                        "user_id": str(state["user_id"]),
                        "research_task_id": str(event.research_task_id),
                        "causal_id": event.causal_id,
                        "correlation_id": event.correlation_id,
                        "event": event.model_dump(mode="json"),
                    },
                    kind=event.actor.kind,
                    actor_id=event.actor.id,
                ),
            )
            hints.append(hint)
        return hints
