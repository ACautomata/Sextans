from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, SystemMessage, ToolMessage

DEFAULT_CONTEXT_WINDOW_TOKENS = 32000
DEFAULT_LLM_MAX_OUTPUT_TOKENS = 8000
DEFAULT_MAX_TOKENS = DEFAULT_CONTEXT_WINDOW_TOKENS - DEFAULT_LLM_MAX_OUTPUT_TOKENS
DEFAULT_TOOL_OUTPUT_MAX_CHARS = 12000


class ContextBudgetConfigError(ValueError):
    """Raised when the context window, input budget or output reservation is invalid."""


@dataclass(frozen=True)
class ContextWindow:
    """Messages that fit inside the configured token budget for one LLM call."""

    system_prompt: str
    messages: list[AnyMessage] = field(default_factory=list)
    dropped_messages: int = 0
    truncated_messages: int = 0


class ContextBudget:
    """Bounds the prompt sent to the LLM without depending on a model tokenizer.

    ``max_tokens`` (``CONTEXT_MAX_TOKENS``) is the input budget for one LLM call.
    ``window_tokens`` (``CONTEXT_WINDOW_TOKENS``) is the model's total context
    window, and ``output_reserve_tokens`` (``LLM_MAX_OUTPUT_TOKENS``) is the
    generation reservation sent to the LLM request. The input budget and output
    reservation must fit inside the total window; the default 32k configuration
    keeps 25% (8000 tokens) for output and estimation error. When
    ``window_tokens`` is omitted, it is inferred as ``max_tokens +
    output_reserve_tokens`` so single-argument callers stay compatible.

    Token usage is a conservative heuristic, not an exact tokenizer: CJK and
    other wide characters count as one token each; whitespace counts as a quarter
    token; ASCII letter runs count as ``ceil(length / divisor)`` with divisors
    3.5 for lowercase prose, 2.3 for runs containing uppercase (SMILES, constants)
    and 1.5 for mixed-case encoded runs; digit runs count as ``ceil(length /
    1.5)``; JSON structural punctuation (``{ } [ ] " : ,``) counts as half a
    token each, and other punctuation or symbols count as one token each. This
    keeps structured content (SMILES, JSON, numeric property tables, serialized
    tool calls) at or above a strong reference tokenizer (OpenAI ``o200k_base``).
    The budget trims oldest conversation blocks first, keeps tool call/result
    pairs together, and truncates oversized tool outputs.
    """

    _MESSAGE_OVERHEAD_TOKENS = 4
    _PREVIEW_MARKER = "…（已截断）"
    _LOWERCASE_LETTER_DIVISOR = 3.5
    _UPPERCASE_LETTER_DIVISOR = 2.3
    _MIXED_CASE_LETTER_DIVISOR = 1.5
    _DIGIT_DIVISOR = 1.5
    _WHITESPACE_TOKENS = 0.25
    _SYMBOL_TOKENS = 1.0
    _JSON_STRUCTURAL_TOKENS = 0.5
    _JSON_STRUCTURAL_SYMBOLS = frozenset('{}[]":,')

    def __init__(
        self,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        tool_output_max_chars: int = DEFAULT_TOOL_OUTPUT_MAX_CHARS,
        *,
        window_tokens: int | None = None,
        output_reserve_tokens: int | None = None,
    ) -> None:
        input_budget = self._positive("CONTEXT_MAX_TOKENS", max_tokens)
        reserve = self._positive(
            "LLM_MAX_OUTPUT_TOKENS",
            DEFAULT_LLM_MAX_OUTPUT_TOKENS
            if output_reserve_tokens is None
            else output_reserve_tokens,
        )
        window = (
            input_budget + reserve
            if window_tokens is None
            else self._positive("CONTEXT_WINDOW_TOKENS", window_tokens)
        )
        self.check_limits(
            window_tokens=window,
            max_tokens=input_budget,
            output_reserve_tokens=reserve,
        )
        self._window_tokens = window
        self._max_tokens = input_budget
        self._output_reserve_tokens = reserve
        self._tool_output_max_chars = self._positive(
            "TOOL_OUTPUT_MAX_CHARS", tool_output_max_chars
        )

    @classmethod
    def check_limits(
        cls,
        *,
        window_tokens: int,
        max_tokens: int,
        output_reserve_tokens: int,
        input_name: str = "CONTEXT_MAX_TOKENS",
    ) -> None:
        window = cls._positive("CONTEXT_WINDOW_TOKENS", window_tokens)
        input_budget = cls._positive(input_name, max_tokens)
        reserve = cls._positive("LLM_MAX_OUTPUT_TOKENS", output_reserve_tokens)
        if input_budget + reserve > window:
            raise ContextBudgetConfigError(
                f"{input_name} + LLM_MAX_OUTPUT_TOKENS "
                f"({input_budget} + {reserve} = {input_budget + reserve}) must not "
                f"exceed CONTEXT_WINDOW_TOKENS ({window})"
            )

    @staticmethod
    def _positive(name: str, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ContextBudgetConfigError(
                f"{name} must be a positive integer, got {value!r}"
            )
        return value

    @property
    def max_tokens(self) -> int:
        """Input prompt budget (``CONTEXT_MAX_TOKENS``), excluding the output reservation."""
        return self._max_tokens

    @property
    def window_tokens(self) -> int:
        """Total model context window (``CONTEXT_WINDOW_TOKENS``)."""
        return self._window_tokens

    @property
    def output_reserve_tokens(self) -> int:
        """Output tokens reserved from the window (``LLM_MAX_OUTPUT_TOKENS``)."""
        return self._output_reserve_tokens

    @property
    def input_budget_tokens(self) -> int:
        """Explicit alias for :attr:`max_tokens`."""
        return self._max_tokens

    @property
    def tool_output_max_chars(self) -> int:
        return self._tool_output_max_chars

    def estimate_text(self, text: str) -> int:
        if not text:
            return 0
        units = 0.0
        index = 0
        length = len(text)
        while index < length:
            char = text[index]
            code = ord(char)
            if self._is_wide_char(code):
                units += 1.0
                index += 1
            elif code < 0x80 and char.isalpha():
                end = index + 1
                while end < length and ord(text[end]) < 0x80 and text[end].isalpha():
                    end += 1
                units += math.ceil((end - index) / self._letter_divisor(text[index:end]))
                index = end
            elif code < 0x80 and char.isdigit():
                end = index + 1
                while end < length and ord(text[end]) < 0x80 and text[end].isdigit():
                    end += 1
                units += math.ceil((end - index) / self._DIGIT_DIVISOR)
                index = end
            elif code < 0x80 and char.isspace():
                units += self._WHITESPACE_TOKENS
                index += 1
            elif char in self._JSON_STRUCTURAL_SYMBOLS:
                units += self._JSON_STRUCTURAL_TOKENS
                index += 1
            else:
                units += self._SYMBOL_TOKENS
                index += 1
        return max(1, math.ceil(units))

    def _letter_divisor(self, run: str) -> float:
        if not any(char.isupper() for char in run):
            return self._LOWERCASE_LETTER_DIVISOR
        upper_after_lower = any(
            run[position].isupper() and run[position - 1].islower()
            for position in range(1, len(run))
        )
        if upper_after_lower:
            return self._MIXED_CASE_LETTER_DIVISOR
        return self._UPPERCASE_LETTER_DIVISOR

    def estimate_message(self, message: AnyMessage) -> int:
        tokens = self._MESSAGE_OVERHEAD_TOKENS + self.estimate_text(
            self._message_text(message)
        )
        if isinstance(message, AIMessage) and message.tool_calls:
            tokens += self.estimate_text(
                json.dumps(message.tool_calls, ensure_ascii=False, default=str)
            )
        return tokens

    def truncate_text(self, text: str, max_chars: int) -> str:
        if max_chars <= 0:
            return ""
        if len(text) <= max_chars:
            return text
        marker = f"…（内容过长已截断，原长 {len(text)} 字符）"
        if max_chars <= len(marker):
            return marker[:max_chars]
        return text[: max_chars - len(marker)] + marker

    def truncate_tool_output(
        self,
        payload: Any,
        *,
        tool: str,
        pinned: dict[str, Any] | None = None,
    ) -> str:
        serialized = json.dumps(payload, ensure_ascii=False, default=str)
        limit = self._tool_output_max_chars
        if len(serialized) <= limit:
            return serialized
        ok = payload.get("ok", True) if isinstance(payload, dict) else True
        base: dict[str, Any] = {
            "ok": ok,
            "truncated": True,
            "tool": tool,
            "original_chars": len(serialized),
        }
        if pinned:
            base.update(pinned)
        probe = json.dumps({**base, "preview": ""}, ensure_ascii=False)
        prefix_len = max(limit - len(probe) - len(self._PREVIEW_MARKER), 0)
        while True:
            preview = (
                serialized[:prefix_len] + self._PREVIEW_MARKER
                if prefix_len > 0
                else self._PREVIEW_MARKER
            )
            text = json.dumps({**base, "preview": preview}, ensure_ascii=False)
            if len(text) <= limit:
                return text
            if prefix_len == 0:
                break
            prefix_len = max(0, prefix_len - (len(text) - limit) - 1)
        return self.truncate_text(serialized, limit)

    def fit(
        self,
        system_prompt: str,
        messages: Sequence[AnyMessage],
        *,
        extra_tokens: int = 0,
    ) -> ContextWindow:
        normalized, truncated = self._normalize(messages)
        blocks = self._blocks(normalized)
        available = max(1, self._max_tokens - max(0, extra_tokens))
        reserve = max(1, available // 4)
        system_prompt = self._fit_system_prompt(system_prompt, available - reserve)
        system_tokens = self._MESSAGE_OVERHEAD_TOKENS + self.estimate_text(system_prompt)
        remaining = max(0, available - system_tokens)
        selected: list[list[AnyMessage]] = []
        for block in reversed(blocks):
            if not selected:
                block_tokens = self._block_tokens(block)
                if block_tokens > remaining:
                    selected.append(self._truncate_block(block, remaining))
                    truncated += 1
                    break
                selected.append(block)
                remaining -= block_tokens
                continue
            block_tokens = self._block_tokens(block)
            if block_tokens > remaining:
                break
            selected.append(block)
            remaining -= block_tokens
        selected.reverse()
        sent = [message for block in selected for message in block]
        kept = len(sent)
        total = sum(len(block) for block in blocks)
        return ContextWindow(
            system_prompt=system_prompt,
            messages=sent,
            dropped_messages=max(0, total - kept),
            truncated_messages=truncated,
        )

    @staticmethod
    def _is_wide_char(code: int) -> bool:
        return (
            0x3000 <= code <= 0x303F
            or 0x3400 <= code <= 0x4DBF
            or 0x4E00 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF
            or 0xFF00 <= code <= 0xFFEF
        )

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

    def _normalize(
        self, messages: Sequence[AnyMessage]
    ) -> tuple[list[AnyMessage], int]:
        normalized: list[AnyMessage] = []
        truncated = 0
        for message in messages:
            if isinstance(message, ToolMessage):
                text = self._message_text(message)
                if len(text) > self._tool_output_max_chars:
                    normalized.append(
                        message.model_copy(
                            update={
                                "content": self.truncate_text(
                                    text, self._tool_output_max_chars
                                )
                            }
                        )
                    )
                    truncated += 1
                    continue
            normalized.append(message)
        return normalized, truncated

    def _blocks(self, messages: Sequence[AnyMessage]) -> list[list[AnyMessage]]:
        blocks: list[list[AnyMessage]] = []
        for message in messages:
            if isinstance(message, SystemMessage):
                continue
            if isinstance(message, ToolMessage):
                if blocks and self._accepts_tool_result(blocks[-1], message):
                    blocks[-1].append(message)
                continue
            blocks.append([message])
        paired: list[list[AnyMessage]] = []
        for block in blocks:
            complete = self._paired_tool_block(block)
            if complete is not None:
                paired.append(complete)
        return paired

    @staticmethod
    def _paired_tool_block(block: list[AnyMessage]) -> list[AnyMessage] | None:
        head = block[0]
        if not isinstance(head, AIMessage):
            return block
        if not head.tool_calls:
            sanitized = ContextBudget._with_tool_calls(head, [])
            return block if sanitized is head else [sanitized]
        results: dict[str, ToolMessage] = {}
        for message in block[1:]:
            if (
                isinstance(message, ToolMessage)
                and message.tool_call_id
                and message.tool_call_id not in results
            ):
                results[message.tool_call_id] = message
        calls: list[dict[str, Any]] = []
        accepted: set[str] = set()
        for call in head.tool_calls:
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id or call_id in accepted:
                continue
            if call_id not in results:
                continue
            accepted.add(call_id)
            calls.append(call)
        if not calls:
            return None
        sanitized = ContextBudget._with_tool_calls(head, calls)
        kept_results = [
            message
            for message in block[1:]
            if isinstance(message, ToolMessage)
            and message.tool_call_id in accepted
            and results.get(message.tool_call_id) is message
        ]
        return [sanitized, *kept_results]

    @staticmethod
    def _with_tool_calls(head: AIMessage, calls: list[dict[str, Any]]) -> AIMessage:
        updates: dict[str, Any] = {}
        if calls != list(head.tool_calls):
            updates["tool_calls"] = calls
        if head.invalid_tool_calls:
            updates["invalid_tool_calls"] = []
        if not updates:
            return head
        return head.model_copy(update=updates)

    @staticmethod
    def _accepts_tool_result(
        block: list[AnyMessage], message: ToolMessage
    ) -> bool:
        head = block[0]
        if not isinstance(head, AIMessage) or not head.tool_calls:
            return False
        if not message.tool_call_id:
            return False
        return any(
            call.get("id") == message.tool_call_id for call in head.tool_calls
        )

    def _block_tokens(self, block: Sequence[AnyMessage]) -> int:
        return sum(self.estimate_message(message) for message in block)

    def _fit_system_prompt(self, system_prompt: str, limit_tokens: int) -> str:
        budget = max(1, limit_tokens - self._MESSAGE_OVERHEAD_TOKENS)
        if self.estimate_text(system_prompt) <= budget:
            return system_prompt
        return self._truncate_text_to_tokens(system_prompt, budget)

    def _truncate_text_to_tokens(self, text: str, max_tokens: int) -> str:
        if max_tokens <= 0:
            return ""
        if self.estimate_text(text) <= max_tokens:
            return text
        low = 0
        high = len(text)
        best = ""
        while low <= high:
            mid = (low + high) // 2
            candidate = self.truncate_text(text, mid)
            if self.estimate_text(candidate) <= max_tokens:
                best = candidate
                low = mid + 1
            else:
                high = mid - 1
        return best

    def _truncate_block(
        self, block: list[AnyMessage], token_limit: int
    ) -> list[AnyMessage]:
        head = block[0]
        if len(block) == 1:
            budget = max(0, token_limit - self._MESSAGE_OVERHEAD_TOKENS)
            if isinstance(head, AIMessage) and head.tool_calls:
                metadata = self.estimate_text(
                    json.dumps(head.tool_calls, ensure_ascii=False, default=str)
                )
                budget = max(0, budget - metadata)
            return [self._with_truncated_content(head, budget)]
        remaining = max(0, token_limit - self.estimate_message(head))
        tools = block[1:]
        per_tool = remaining // max(1, len(tools))
        truncated: list[AnyMessage] = [head]
        for tool_message in tools:
            budget = max(0, per_tool - self._MESSAGE_OVERHEAD_TOKENS)
            truncated.append(self._with_truncated_content(tool_message, budget))
        return truncated

    def _with_truncated_content(
        self, message: AnyMessage, token_budget: int
    ) -> AnyMessage:
        text = self._message_text(message)
        shortened = self._truncate_text_to_tokens(text, token_budget)
        if shortened == text:
            return message
        return message.model_copy(update={"content": shortened})
