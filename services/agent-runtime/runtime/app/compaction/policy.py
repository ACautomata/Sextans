from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, SystemMessage, ToolMessage

from runtime.app.compaction.model import CompactionConfig, TailSelection
from runtime.app.compaction.ports import CompactionBudget
from runtime.app.conversation import MessageText, ToolCallPairing


@dataclass(frozen=True)
class ConversationBlock:
    """One checkpoint message group starting at a non-tool message index."""

    start_index: int
    messages: tuple[AnyMessage, ...]


class CompactionPolicy:
    """Owns trigger estimation, safe watermark bounds and verbatim tail selection."""

    def __init__(self, config: CompactionConfig, budget: CompactionBudget) -> None:
        self._config = config
        self._budget = budget
        self._pairing = ToolCallPairing()

    def estimate_prompt_tokens(
        self,
        system_prompt: str,
        schemas: Sequence[dict[str, Any]],
        messages: Sequence[AnyMessage],
    ) -> int:
        extra = self._budget.estimate_text(
            json.dumps(list(schemas), ensure_ascii=False, default=str)
        )
        system = self._budget.message_overhead_tokens + self._budget.estimate_text(
            system_prompt
        )
        body = sum(
            self._budget.estimate_message(message)
            for message in messages
            if not isinstance(message, SystemMessage)
        )
        return system + extra + body

    def should_trigger(self, context_tokens: int) -> bool:
        return context_tokens > self._config.trigger_fraction * self._budget.input_budget_tokens

    def fit_system(
        self, system_prompt: str, schemas: Sequence[dict[str, Any]]
    ) -> str:
        extra = self._budget.estimate_text(
            json.dumps(list(schemas), ensure_ascii=False, default=str)
        )
        available = max(1, self._budget.input_budget_tokens - extra)
        reserve = max(1, available // 4)
        return self._budget.fit_system_prompt(system_prompt, available - reserve)

    @staticmethod
    def can_advance(tail_start_index: int, base_index: int) -> bool:
        return tail_start_index > base_index

    def select_tail(self, state: dict[str, Any], min_index: int = 0) -> TailSelection:
        messages: list[AnyMessage] = list(state.get("messages") or [])
        blocks = self._blocks(messages)
        protected_start = self._protected_start(state, blocks, len(messages))

        candidates: list[tuple[int, list[AnyMessage]]] = []
        for block in blocks:
            if block.start_index < min_index or block.start_index >= protected_start:
                continue
            clean = self._clean_block(block.messages)
            if clean is not None:
                candidates.append((block.start_index, clean))

        protected_raw = [
            message
            for block in blocks
            if block.start_index >= protected_start
            for message in block.messages
        ]
        protected_tail = self._budget.normalize_tool_outputs(protected_raw)
        protected_tokens = sum(
            self._budget.estimate_message(message) for message in protected_tail
        )
        tail_budget = int(
            self._config.tail_fraction * self._budget.input_budget_tokens
        )
        remaining = tail_budget - protected_tokens

        selected: list[tuple[int, list[AnyMessage]]] = []
        for start_index, block in reversed(candidates):
            cost = sum(self._budget.estimate_message(m) for m in block)
            if cost <= remaining:
                selected.append((start_index, block))
                remaining -= cost
                continue
            if not selected and remaining > 0:
                selected.append(
                    (start_index, self._shrink_block(block, remaining))
                )
            break
        selected.reverse()

        if selected:
            tail_start_index = selected[0][0]
            tail_messages = [
                message for _, block in selected for message in block
            ] + list(protected_tail)
        else:
            tail_start_index = max(min_index, protected_start)
            tail_messages = list(protected_tail)
        return TailSelection(
            tail_start_index=tail_start_index, tail_messages=tail_messages
        )

    def _blocks(self, messages: Sequence[AnyMessage]) -> list[ConversationBlock]:
        blocks: list[ConversationBlock] = []
        for index, message in enumerate(messages):
            if isinstance(message, SystemMessage):
                continue
            if isinstance(message, ToolMessage):
                if blocks and self._pairing.accepts_tool_result(
                    blocks[-1].messages[0], message
                ):
                    last = blocks[-1]
                    blocks[-1] = ConversationBlock(
                        last.start_index, (*last.messages, message)
                    )
                continue
            blocks.append(ConversationBlock(index, (message,)))
        return blocks

    def _protected_start(
        self,
        state: dict[str, Any],
        blocks: Sequence[ConversationBlock],
        message_count: int,
    ) -> int:
        pending_ids = {
            str(wait["tool_call_id"])
            for wait in (state.get("pending_waits") or [])
            if isinstance(wait, dict) and wait.get("tool_call_id")
        }
        tool_ai_starts = [
            block.start_index
            for block in blocks
            if isinstance(block.messages[0], AIMessage)
            and bool(block.messages[0].tool_calls)
        ]
        last_tool_ai_start = max(tool_ai_starts, default=-1)
        has_gate = bool(state.get("pending_gate") or state.get("pending_review"))

        protected: list[int] = []
        for block in blocks:
            head = block.messages[0]
            if not isinstance(head, AIMessage) or not head.tool_calls:
                continue
            call_ids = {
                str(call.get("id"))
                for call in head.tool_calls
                if call.get("id") is not None
            }
            answered = {
                item.tool_call_id
                for item in block.messages[1:]
                if isinstance(item, ToolMessage) and item.tool_call_id
            }
            unanswered = not call_ids <= answered
            pending_overlap = bool(call_ids & pending_ids)
            gated = has_gate and block.start_index >= last_tool_ai_start
            if unanswered or pending_overlap or gated:
                protected.append(block.start_index)
        return min(protected) if protected else message_count

    def _clean_block(
        self, group: Sequence[AnyMessage]
    ) -> list[AnyMessage] | None:
        turn = self._pairing.pair(group)
        if turn is None:
            return None
        tail = list(group[1:])
        ordered = [turn.head, *(tail[index] for index in turn.result_indices)]
        return self._budget.normalize_tool_outputs(ordered)

    def _shrink_block(
        self, block: Sequence[AnyMessage], budget_tokens: int
    ) -> list[AnyMessage]:
        limit = max(1, budget_tokens)
        total = sum(self._budget.estimate_message(m) for m in block)
        if total <= limit:
            return list(block)
        shrunk: list[AnyMessage] = []
        for message in block:
            tokens = self._budget.estimate_message(message)
            share = max(0, int(limit * tokens / total))
            text = MessageText(message.content).value
            non_text = max(0, tokens - self._budget.estimate_text(text))
            allowed = max(0, share - non_text)
            content = self._budget.truncate_text_to_tokens(text, allowed)
            shrunk.append(message.model_copy(update={"content": content}))
        return shrunk
