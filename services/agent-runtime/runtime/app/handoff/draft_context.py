from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from sextans.contracts import HandoffDraftContextReport

from runtime.app.context import ContextBudget


@dataclass(frozen=True)
class HandoffDraftMessage:
    """A conversation message together with its position for loss accounting."""

    position: int
    message: AnyMessage


@dataclass(frozen=True)
class HandoffDraftTurn:
    """One assistant turn together with its paired tool results, trimmed as a unit."""

    entries: tuple[HandoffDraftMessage, ...]


@dataclass(frozen=True)
class HandoffDraftRenderedTurn:
    """A turn rendered within a token limit, with the positions whose text was cut."""

    entries: tuple[HandoffDraftMessage, ...] = ()
    truncated_positions: frozenset[int] = frozenset()
    tokens: int = 0


@dataclass(frozen=True)
class HandoffDraftContextPlan:
    """Rendered conversation pieces and their loss accounting."""

    head: tuple[HandoffDraftMessage, ...] = ()
    digest: HumanMessage | None = None
    tail: tuple[HandoffDraftMessage, ...] = ()
    included_positions: frozenset[int] = frozenset()
    summarized_positions: frozenset[int] = frozenset()
    truncated_positions: frozenset[int] = frozenset()


@dataclass(frozen=True)
class HandoffDraftContext:
    """The exact prompt content and loss report for one handoff draft call."""

    system_prompt: str
    messages: list[AnyMessage] = field(default_factory=list)
    report: HandoffDraftContextReport = field(default_factory=HandoffDraftContextReport)


class HandoffDraftContextBuilder:
    """Prepares handoff draft input without silently dropping early conversation.

    The draft call uses its own token budget. Instead of the chat oldest-first
    trimmer, it keeps the earliest turns (where task constraints are usually
    stated) as a head segment and the newest turns as a tail segment, then
    condenses the omitted middle into a deterministic excerpt digest. The digest
    costs no extra LLM call and cannot hallucinate; it is clearly labelled as
    incomplete. The returned report counts what was included verbatim,
    summarized, truncated or dropped so the preview can tell the user when
    information was lost.
    """

    _HEAD_SHARE_PERCENT = 35
    _DIGEST_SHARE_PERCENT = 20
    _MESSAGE_OVERHEAD_TOKENS = 4
    _DIGEST_HEADER = "以下是从较早对话中压缩出的消息摘录，内容可能不完整，仅供交接参考："
    _MIN_DIGEST_LINE_TOKENS = 24
    _MAX_EXCERPT_CHARS = 240

    def __init__(self, context_budget: ContextBudget) -> None:
        self._context_budget = context_budget

    def build(
        self,
        system_prompt: str,
        messages: Sequence[AnyMessage],
        *,
        suffix: Sequence[AnyMessage] = (),
    ) -> HandoffDraftContext:
        conversation = [
            HandoffDraftMessage(position=position, message=message)
            for position, message in enumerate(
                item for item in messages if not isinstance(item, SystemMessage)
            )
        ]
        turns = self._turns(conversation)
        turn_tokens = [self._turn_tokens(turn) for turn in turns]
        suffix_tokens = sum(
            self._context_budget.estimate_message(message) for message in suffix
        )
        available = max(1, self._context_budget.max_tokens - suffix_tokens)
        reserve = max(1, available // 4)
        system_prompt = self._fit_system_prompt(system_prompt, available - reserve)
        system_tokens = self._MESSAGE_OVERHEAD_TOKENS + self._context_budget.estimate_text(
            system_prompt
        )
        context_tokens = max(0, available - system_tokens)
        plan = self._plan(turns, turn_tokens, context_tokens)
        all_positions = {entry.position for entry in conversation}
        included = set(plan.included_positions)
        summarized = set(plan.summarized_positions) - included
        dropped = all_positions - included - summarized
        report = HandoffDraftContextReport(
            total_messages=len(conversation),
            included_messages=len(included),
            summarized_messages=len(summarized),
            dropped_messages=len(dropped),
            truncated_messages=len(plan.truncated_positions & included),
            max_tokens=self._context_budget.max_tokens,
        )
        sent: list[AnyMessage] = [entry.message for entry in plan.head]
        if plan.digest is not None:
            sent.append(plan.digest)
        sent.extend(entry.message for entry in plan.tail)
        sent.extend(suffix)
        return HandoffDraftContext(
            system_prompt=system_prompt,
            messages=sent,
            report=report,
        )

    def _plan(
        self,
        turns: list[HandoffDraftTurn],
        turn_tokens: list[int],
        context_tokens: int,
    ) -> HandoffDraftContextPlan:
        if not turns:
            return HandoffDraftContextPlan()
        if sum(turn_tokens) <= context_tokens:
            entries = tuple(entry for turn in turns for entry in turn.entries)
            return HandoffDraftContextPlan(
                head=entries,
                included_positions=frozenset(entry.position for entry in entries),
            )
        head_budget = (
            max(1, context_tokens * self._HEAD_SHARE_PERCENT // 100)
            if context_tokens > 0
            else 0
        )
        digest_reserve = context_tokens * self._DIGEST_SHARE_PERCENT // 100
        head_entries: list[HandoffDraftMessage] = []
        truncated: set[int] = set()
        used_head = 0
        head_end = 0
        while head_end < len(turns):
            cost = turn_tokens[head_end]
            if used_head + cost <= head_budget:
                head_entries.extend(turns[head_end].entries)
                used_head += cost
                head_end += 1
                continue
            if head_end == 0 and head_budget > 0:
                rendered = self._render_turn(turns[0], head_budget)
                if rendered.entries:
                    head_entries.extend(rendered.entries)
                    truncated.update(rendered.truncated_positions)
                    used_head += rendered.tokens
                    head_end = 1
            break
        tail_available = max(0, context_tokens - used_head - digest_reserve)
        tail_chunks: list[tuple[HandoffDraftMessage, ...]] = []
        used_tail = 0
        tail_start = len(turns)
        while tail_start > head_end:
            index = tail_start - 1
            cost = turn_tokens[index]
            if used_tail + cost <= tail_available:
                tail_chunks.append(turns[index].entries)
                used_tail += cost
                tail_start -= 1
                continue
            if tail_start == len(turns):
                rendered = self._render_turn(turns[index], tail_available)
                if rendered.entries:
                    tail_chunks.append(rendered.entries)
                    truncated.update(rendered.truncated_positions)
                    used_tail += rendered.tokens
                    tail_start -= 1
            break
        tail_chunks.reverse()
        tail_entries = tuple(entry for chunk in tail_chunks for entry in chunk)
        digest_available = max(0, context_tokens - used_head - used_tail)
        digest, summarized = self._digest(turns[head_end:tail_start], digest_available)
        included_positions = frozenset(
            entry.position for entry in (*head_entries, *tail_entries)
        )
        return HandoffDraftContextPlan(
            head=tuple(head_entries),
            digest=digest,
            tail=tail_entries,
            included_positions=included_positions,
            summarized_positions=frozenset(summarized),
            truncated_positions=frozenset(truncated),
        )

    def _digest(
        self,
        middle: Sequence[HandoffDraftTurn],
        token_limit: int,
    ) -> tuple[HumanMessage | None, set[int]]:
        if not middle or token_limit <= 0:
            return None, set()
        header_tokens = self._MESSAGE_OVERHEAD_TOKENS + self._context_budget.estimate_text(
            self._DIGEST_HEADER
        )
        if header_tokens >= token_limit:
            return None, set()
        remaining = token_limit - header_tokens
        lines: list[str] = []
        summarized: set[int] = set()
        exhausted = False
        for turn in middle:
            if exhausted:
                break
            for entry in turn.entries:
                text = self._digest_text(entry.message)
                if not text:
                    continue
                line = f"{self._role_label(entry.message)}：{self._excerpt(text)}"
                line_tokens = self._context_budget.estimate_text(line) + 1
                if line_tokens <= remaining:
                    lines.append(line)
                    summarized.add(entry.position)
                    remaining -= line_tokens
                    continue
                if remaining >= self._MIN_DIGEST_LINE_TOKENS:
                    shortened = self._truncate_text_to_tokens(line, remaining - 1)
                    if shortened:
                        lines.append(shortened)
                        summarized.add(entry.position)
                exhausted = True
                break
        if not lines:
            return None, set()
        content = self._DIGEST_HEADER + "\n" + "\n".join(lines)
        return HumanMessage(content=content), summarized

    def _render_turn(self, turn: HandoffDraftTurn, token_limit: int) -> HandoffDraftRenderedTurn:
        if token_limit <= 0 or not turn.entries:
            return HandoffDraftRenderedTurn()
        structural = 0
        needs: list[int] = []
        for entry in turn.entries:
            text = self._message_text(entry.message)
            text_tokens = self._context_budget.estimate_text(text)
            structural += (
                self._context_budget.estimate_message(entry.message) - text_tokens
            )
            needs.append(text_tokens)
        if structural > token_limit:
            return self._render_without_tool_structure(turn, token_limit)
        content_budget = token_limit - structural
        allocations = self._allocate_content_tokens(needs, content_budget)
        rendered: list[HandoffDraftMessage] = []
        truncated: set[int] = set()
        for index, entry in enumerate(turn.entries):
            need = needs[index]
            allocation = allocations[index]
            text = self._message_text(entry.message)
            if need <= allocation:
                rendered.append(entry)
                continue
            shortened = self._truncate_text_to_tokens(text, allocation)
            rendered.append(
                HandoffDraftMessage(
                    position=entry.position,
                    message=entry.message.model_copy(update={"content": shortened}),
                )
            )
            if shortened != text:
                truncated.add(entry.position)
        tokens = sum(
            self._context_budget.estimate_message(entry.message) for entry in rendered
        )
        return HandoffDraftRenderedTurn(
            entries=tuple(rendered),
            truncated_positions=frozenset(truncated),
            tokens=tokens,
        )

    def _render_without_tool_structure(
        self, turn: HandoffDraftTurn, token_limit: int
    ) -> HandoffDraftRenderedTurn:
        """Falls back to the assistant text alone when tool metadata cannot fit."""
        head = turn.entries[0]
        if not isinstance(head.message, AIMessage) or not head.message.tool_calls:
            return HandoffDraftRenderedTurn()
        text = self._message_text(head.message)
        if not text.strip():
            return HandoffDraftRenderedTurn()
        budget = token_limit - self._MESSAGE_OVERHEAD_TOKENS
        if budget <= 0:
            return HandoffDraftRenderedTurn()
        shortened = self._truncate_text_to_tokens(text, budget)
        sanitized = head.message.model_copy(
            update={
                "content": shortened,
                "tool_calls": [],
                "invalid_tool_calls": [],
            }
        )
        rendered = HandoffDraftMessage(position=head.position, message=sanitized)
        truncated = frozenset({head.position}) if shortened != text else frozenset()
        return HandoffDraftRenderedTurn(
            entries=(rendered,),
            truncated_positions=truncated,
            tokens=self._context_budget.estimate_message(sanitized),
        )

    def _allocate_content_tokens(self, needs: Sequence[int], budget: int) -> list[int]:
        total = sum(needs)
        if total <= budget:
            return list(needs)
        if total <= 0 or budget <= 0:
            return [0 for _ in needs]
        return [budget * need // total for need in needs]

    def _turns(self, conversation: Sequence[HandoffDraftMessage]) -> list[HandoffDraftTurn]:
        grouped: list[list[HandoffDraftMessage]] = []
        for entry in conversation:
            if isinstance(entry.message, ToolMessage):
                if grouped and self._accepts_tool_result(grouped[-1], entry.message):
                    grouped[-1].append(entry)
                continue
            grouped.append([entry])
        turns: list[HandoffDraftTurn] = []
        for group in grouped:
            paired = self._paired_turn(group)
            if paired is not None:
                turns.append(paired)
        return turns

    def _accepts_tool_result(
        self, group: Sequence[HandoffDraftMessage], message: ToolMessage
    ) -> bool:
        head = group[0].message
        if not isinstance(head, AIMessage) or not head.tool_calls:
            return False
        if not message.tool_call_id:
            return False
        return any(call.get("id") == message.tool_call_id for call in head.tool_calls)

    def _paired_turn(
        self, group: Sequence[HandoffDraftMessage]
    ) -> HandoffDraftTurn | None:
        head = group[0]
        if not isinstance(head.message, AIMessage):
            return HandoffDraftTurn(entries=tuple(group))
        message = head.message
        if message.invalid_tool_calls:
            message = message.model_copy(update={"invalid_tool_calls": []})
            head = HandoffDraftMessage(position=head.position, message=message)
        if not message.tool_calls:
            return HandoffDraftTurn(entries=(head, *group[1:]))
        results: dict[str, HandoffDraftMessage] = {}
        for entry in group[1:]:
            item = entry.message
            if (
                isinstance(item, ToolMessage)
                and item.tool_call_id
                and item.tool_call_id not in results
            ):
                results[item.tool_call_id] = entry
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
            if not self._message_text(message).strip():
                return None
            return HandoffDraftTurn(entries=(head,))
        if calls != list(message.tool_calls):
            message = message.model_copy(update={"tool_calls": calls})
            head = HandoffDraftMessage(position=head.position, message=message)
        kept = [head]
        for entry in group[1:]:
            item = entry.message
            if (
                isinstance(item, ToolMessage)
                and item.tool_call_id in accepted
                and results.get(item.tool_call_id) is entry
            ):
                kept.append(entry)
        return HandoffDraftTurn(entries=tuple(kept))

    def _turn_tokens(self, turn: HandoffDraftTurn) -> int:
        return sum(
            self._context_budget.estimate_message(entry.message) for entry in turn.entries
        )

    def _fit_system_prompt(self, system_prompt: str, limit_tokens: int) -> str:
        budget = max(1, limit_tokens - self._MESSAGE_OVERHEAD_TOKENS)
        if self._context_budget.estimate_text(system_prompt) <= budget:
            return system_prompt
        return self._truncate_text_to_tokens(system_prompt, budget)

    def _truncate_text_to_tokens(self, text: str, max_tokens: int) -> str:
        if max_tokens <= 0:
            return ""
        if self._context_budget.estimate_text(text) <= max_tokens:
            return text
        low = 0
        high = len(text)
        best = ""
        while low <= high:
            mid = (low + high) // 2
            candidate = self._context_budget.truncate_text(text, mid)
            if self._context_budget.estimate_text(candidate) <= max_tokens:
                best = candidate
                low = mid + 1
            else:
                high = mid - 1
        return best

    def _digest_text(self, message: AnyMessage) -> str:
        if not isinstance(message, (HumanMessage, AIMessage)):
            return ""
        return " ".join(self._message_text(message).split())

    def _role_label(self, message: AnyMessage) -> str:
        return "用户" if isinstance(message, HumanMessage) else "助手"

    def _excerpt(self, text: str) -> str:
        if len(text) <= self._MAX_EXCERPT_CHARS:
            return text
        return text[: self._MAX_EXCERPT_CHARS - 1] + "…"

    def _message_text(self, message: AnyMessage) -> str:
        content = message.content
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in content
            )
        return str(content)
