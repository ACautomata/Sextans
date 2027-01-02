from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage
from langchain_core.runnables.config import ensure_config
from sextans.contracts.goals import GOAL_TOOLS

from runtime.app.archive.model import ArchiveUnavailable
from runtime.app.compaction.model import CompactionView, ContextProjection
from runtime.app.compaction.ports import PromptCompactor
from runtime.app.context import ContextBudget, ContextWindow
from runtime.app.execution.ports import TrajectoryRecorder
from runtime.app.goal import GoalInstructions
from runtime.app.memory.l0 import MemoryL0Source
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder

logger = logging.getLogger("runtime.app.execution.model_turn")


@dataclass(frozen=True)
class TrimmedRecord:
    """Archive reference and disposition of one message omitted or shortened in the prompt."""

    record_id: UUID
    message_id: str | None
    omitted: bool
    truncated: bool
    original_chars: int

    def to_payload(self) -> dict[str, Any]:
        return {
            "record_id": str(self.record_id),
            "message_id": self.message_id,
            "omitted": self.omitted,
            "truncated": self.truncated,
            "original_chars": self.original_chars,
        }


@dataclass(frozen=True)
class TrimDecision:
    """Archive-backed references and audit details for prompt trimming."""

    references: tuple[UUID, ...]
    records: tuple[TrimmedRecord, ...]


@dataclass(frozen=True)
class PromptAssembly:
    """Complete model-bound prompt and its trim decision from the pre-model seam."""

    system_prompt: str
    messages: list[AnyMessage]
    dropped_messages: int
    truncated_messages: int
    trim: TrimDecision
    input_messages: list[AnyMessage]
    projection: ContextProjection | None = None

    @property
    def prompt_trimmed(self) -> bool:
        return bool(self.dropped_messages or self.truncated_messages)

    @property
    def trim_references(self) -> tuple[UUID, ...]:
        return self.trim.references

    def trimmed_payload(self) -> dict[str, Any]:
        return {
            "dropped_messages": self.dropped_messages,
            "truncated_messages": self.truncated_messages,
            "prompt_trimmed": True,
            "raw_records_retained": True,
            "omitted_records": [record.to_payload() for record in self.trim.records],
            "omitted_record_ids": [str(ref) for ref in self.trim.references],
        }

    def request_payload(self, schemas: list[dict[str, Any]]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "messages": [message.model_dump(mode="json") for message in self.input_messages],
            "tools": schemas,
            "prompt_trimmed": self.prompt_trimmed,
            "context_trim_record_ids": [str(ref) for ref in self.trim.references],
        }
        if self.projection is not None:
            payload["context_projection"] = {
                "projection_id": str(self.projection.projection_id),
                "content_hash": self.projection.content_hash,
                "algorithm_version": self.projection.algorithm_version,
                "from_seq": self.projection.from_seq,
                "to_seq": self.projection.to_seq,
                "tail_start_message_id": self.projection.tail_start_message_id,
            }
        return payload


class PromptAssembler:
    """Single pre-model assembly seam composing system block, history view and trim decision."""

    def __init__(
        self,
        catalog: ToolCatalog,
        skill_tools: SkillActivationCommands,
        prompt: AgentPromptBuilder,
        context_budget: ContextBudget,
        trajectory: TrajectoryRecorder,
        *,
        l0_source: MemoryL0Source | None = None,
        compaction: PromptCompactor | None = None,
    ) -> None:
        self._catalog = catalog
        self._skill_tools = skill_tools
        self._prompt = prompt
        self._context = context_budget
        self._trajectory = trajectory
        self._l0_source = l0_source
        self._compaction = compaction

    @property
    def has_compaction(self) -> bool:
        return self._compaction is not None

    @property
    def input_budget_tokens(self) -> int:
        """Input token budget the 上下文用量 is compared against."""
        return self._context.input_budget_tokens

    def estimate_usage_tokens(
        self,
        assembly: PromptAssembly,
        schemas: list[dict[str, Any]],
    ) -> int:
        """Token estimate of the fully assembled prompt before one model call.

        Covers the system block (including the read-only ``<memory_l0>`` block),
        the tool schemas bound to the call and every message sent to the model,
        including the read-only goal instruction prefix assembled next to the
        system prompt.
        """
        system_tokens = self._context.message_overhead_tokens + self._context.estimate_text(
            assembly.system_prompt
        )
        schema_tokens = self._context.estimate_text(
            json.dumps(list(schemas), ensure_ascii=False, default=str)
        )
        body_tokens = sum(
            self._context.estimate_message(message)
            for message in assembly.input_messages
            if not (
                isinstance(message, SystemMessage)
                and message.content == assembly.system_prompt
            )
        )
        return system_tokens + schema_tokens + body_tokens

    def tool_schemas(self) -> list[dict[str, Any]]:
        return [*self._catalog.tool_schemas(), *self._skill_tools.tool_schemas()]

    def schemas_for(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        if state.get("goal") and state.get("pending_waits"):
            return []
        allowed = state.get("allowed_tools")
        goal = state.get("goal")
        main = state.get("actor_kind") == "main_assistant"
        schemas = [
            schema for schema in self.tool_schemas()
            if schema["name"] not in GOAL_TOOLS or (
                goal and (schema["name"] == "get_goal" or (main and goal["status"] == "running"))
            )
        ]
        if allowed is None:
            return schemas
        permitted = {*allowed, "suggest_teammate", "get_goal"}
        return [schema for schema in schemas if schema["name"] in permitted]

    def system_block(
        self, state: dict[str, Any], l0_section: str | None = None
    ) -> str:
        """Compose system prompt, placing the memory L0 block first to avoid tail cuts."""
        base = self._prompt.build(state)
        if not l0_section:
            return base
        return f"{l0_section}\n\n{base}"

    async def memory_l0_section(self, state: dict[str, Any]) -> str | None:
        """Read the active pinned memory-card L0 block for the task, if present."""
        if self._l0_source is None:
            return None
        try:
            tenant_id = UUID(str(state.get("tenant_id", "")))
            session_id = UUID(str(state.get("session_id", "")))
        except (TypeError, ValueError):
            return None
        try:
            block = await self._l0_source.render(
                tenant_id=tenant_id, session_id=session_id
            )
        except Exception as exc:
            logger.warning(
                "optional memory L0 omitted for session %s after read/render failure: %s",
                session_id,
                type(exc).__name__,
            )
            return None
        if block is None:
            return None
        if not isinstance(block, str) or not block.strip():
            logger.warning(
                "optional memory L0 omitted for session %s after invalid block payload",
                session_id,
            )
            return None
        return block

    def history_view(
        self,
        state: dict[str, Any],
        system_prompt: str,
        schemas: list[dict[str, Any]],
    ) -> ContextWindow:
        extra_tokens = self._context.estimate_text(
            json.dumps(schemas, ensure_ascii=False, default=str)
        )
        window = self._context.fit(
            system_prompt, state["messages"], extra_tokens=extra_tokens
        )
        if window.dropped_messages or window.truncated_messages:
            session_id = str(state.get("session_id", ""))
            logger.info(
                "context window trimmed conversation history for session %s",
                session_id,
                extra={
                    "session_id": session_id,
                    "dropped_messages": window.dropped_messages,
                    "truncated_messages": window.truncated_messages,
                },
            )
        return window

    async def trim_decision(
        self,
        state: dict[str, Any],
        window: ContextWindow,
    ) -> TrimDecision:
        await self._trajectory.ensure_messages(state)
        return await self._trim_decision_for(
            state, list(state["messages"]), list(window.messages)
        )

    async def _projection_trim_decision(
        self,
        state: dict[str, Any],
        view: CompactionView,
    ) -> TrimDecision:
        """Audit prompt-side tail changes in a projection view like deterministic trim."""
        checkpoint_messages = list(state.get("messages") or [])
        tail_start = view.projection.locate_tail(checkpoint_messages)
        checkpoint_tail = (
            checkpoint_messages[tail_start:] if tail_start is not None else []
        )
        sent_tail = [
            message
            for message in view.messages
            if not message.additional_kwargs.get("derived_context")
        ]
        await self._trajectory.ensure_messages(state)
        return await self._trim_decision_for(state, checkpoint_tail, sent_tail)

    async def _trim_decision_for(
        self,
        state: dict[str, Any],
        checkpoint_messages: list[AnyMessage],
        sent_messages: list[AnyMessage],
    ) -> TrimDecision:
        references: list[UUID] = []
        records: list[TrimmedRecord] = []
        for message in checkpoint_messages:
            sent = next(
                (candidate for candidate in sent_messages if candidate.id == message.id),
                None,
            )
            if sent is not None and sent.content == message.content:
                continue
            reference = self._trajectory.reference_for_message(state, message)
            if reference is None:
                raise ArchiveUnavailable("trimmed message has no permanent raw record")
            references.append(reference)
            records.append(
                TrimmedRecord(
                    record_id=reference,
                    message_id=message.id,
                    omitted=sent is None,
                    truncated=sent is not None,
                    original_chars=len(str(message.content)),
                )
            )
        return TrimDecision(references=tuple(references), records=tuple(records))

    async def assemble(
        self,
        state: dict[str, Any],
        schemas: list[dict[str, Any]],
        *,
        force_compaction: bool = False,
    ) -> PromptAssembly:
        l0_section = await self.memory_l0_section(state)
        system_prompt = self.system_block(state, l0_section)
        goal = state.get("goal")
        user_data = []
        prefix = []
        if goal and goal["status"] not in {"completed", "cancelled"}:
            if state.get("actor_kind") == "main_assistant" and goal["status"] == "running":
                prefix = [GoalInstructions.prefix]
            data = "自主目标（只读）：" + json.dumps(goal, ensure_ascii=False)
            user_data = [HumanMessage(content=data)]
            # Both history fitters use schemas only to reserve non-compactable tokens.
            # The provider receives the original schemas and separate user-level data.
            schemas = [*schemas, {"fixed": prefix[0].content if prefix else "", "user": data}]
        if self._compaction is not None:
            raw_thread_id = ensure_config().get("configurable", {}).get("thread_id")
            thread_id = (
                str(raw_thread_id) if raw_thread_id is not None else None
            )
            view = await self._compaction.view_for(
                state,
                system_prompt,
                schemas,
                thread_id=thread_id,
                force=force_compaction,
            )
            if view is not None:
                trim = await self._projection_trim_decision(state, view)
                return PromptAssembly(
                    system_prompt=view.system_prompt,
                    messages=view.messages,
                    dropped_messages=sum(
                        1 for record in trim.records if record.omitted
                    ),
                    truncated_messages=sum(
                        1 for record in trim.records if record.truncated
                    ),
                    trim=trim,
                    input_messages=[
                        *prefix, SystemMessage(content=view.system_prompt),
                        *user_data,
                        *view.messages,
                    ],
                    projection=view.projection,
                )
        window = self.history_view(state, system_prompt, schemas)
        trim = await self.trim_decision(state, window)
        return PromptAssembly(
            system_prompt=window.system_prompt,
            messages=window.messages,
            dropped_messages=window.dropped_messages,
            truncated_messages=window.truncated_messages,
            trim=trim,
            input_messages=[
                *prefix, SystemMessage(content=window.system_prompt),
                *user_data, *window.messages,
            ],
        )
