from __future__ import annotations

import json
import re
from collections import OrderedDict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, SystemMessage, ToolMessage

from runtime.app.conversation import MessageText, ToolCallPairing

DEFAULT_CONTEXT_WINDOW_TOKENS = 32000
DEFAULT_LLM_MAX_OUTPUT_TOKENS = 8000
DEFAULT_MAX_TOKENS = DEFAULT_CONTEXT_WINDOW_TOKENS - DEFAULT_LLM_MAX_OUTPUT_TOKENS
DEFAULT_TOOL_OUTPUT_MAX_CHARS = 12000
DEFAULT_CHECKPOINT_TOOL_RESULT_MAX_CHARS = 64000
DEFAULT_CHECKPOINT_SESSION_TOOL_RESULT_MAX_CHARS = 256000


class ContextBudgetConfigError(ValueError):
    """Raised when a context, retention or output budget setting is invalid."""


@dataclass(frozen=True)
class BudgetAmount:
    """A validated positive integer budget or retention setting."""

    name: str
    value: int

    def __post_init__(self) -> None:
        if isinstance(self.value, bool) or not isinstance(self.value, int) or self.value <= 0:
            raise ContextBudgetConfigError(
                f"{self.name} must be a positive integer, got {self.value!r}"
            )


class ToolOutputPreview:
    """Renders a bounded JSON preview envelope for an oversized tool result.

    Small payloads serialize unchanged. Oversized payloads become a JSON object with
    ``ok``, ``truncated``, ``tool``, ``original_chars``, optional pinned metadata and
    a ``preview`` prefix. An already truncated envelope keeps its ``original_chars``,
    ``reason``, ``raw_record_id`` and ``preview`` source instead of wrapping itself
    again, so old truncated checkpoints never look restored.
    """

    _PREVIEW_MARKER = "…（已截断）"
    _TEXT_MARKER = "…（内容过长已截断，原长 {length} 字符）"

    def serialize(self, payload: Any) -> str:
        return json.dumps(payload, ensure_ascii=False, default=str)

    def truncate_text(self, text: str, max_chars: int) -> str:
        if max_chars <= 0:
            return ""
        if len(text) <= max_chars:
            return text
        marker = self._TEXT_MARKER.format(length=len(text))
        if max_chars <= len(marker):
            return marker[:max_chars]
        return text[: max_chars - len(marker)] + marker

    def render(
        self,
        payload: Any,
        *,
        limit: int,
        tool: str,
        pinned: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        allow_metadata_overflow: bool = False,
    ) -> str:
        serialized = self.serialize(payload)
        if len(serialized) <= limit:
            return serialized
        payload_dict = payload if isinstance(payload, dict) else None
        already_truncated = payload_dict is not None and payload_dict.get("truncated") is True
        ok = payload_dict.get("ok", True) if payload_dict is not None else True
        original_chars = (
            payload_dict.get("original_chars", len(serialized))
            if already_truncated and payload_dict is not None
            else len(serialized)
        )
        base: dict[str, Any] = {
            "ok": ok,
            "truncated": True,
            "tool": tool,
            "original_chars": original_chars,
        }
        if already_truncated and payload_dict is not None:
            for key in ("reason", "raw_record_id"):
                if key in payload_dict:
                    base[key] = payload_dict[key]
        if metadata:
            base.update(metadata)
        if pinned:
            base.update(pinned)
        prior_preview = (
            payload_dict.get("preview") if already_truncated and payload_dict is not None else None
        )
        source = prior_preview if isinstance(prior_preview, str) else serialized
        probe = json.dumps({**base, "preview": ""}, ensure_ascii=False, default=str)
        prefix_len = max(limit - len(probe) - len(self._PREVIEW_MARKER), 0)
        while True:
            preview = (
                source[:prefix_len] + self._PREVIEW_MARKER
                if prefix_len > 0
                else self._PREVIEW_MARKER
            )
            text = json.dumps({**base, "preview": preview}, ensure_ascii=False, default=str)
            if len(text) <= limit:
                return text
            if prefix_len == 0:
                break
            prefix_len = max(0, prefix_len - (len(text) - limit) - 1)
        if allow_metadata_overflow:
            return json.dumps({**base, "preview": ""}, ensure_ascii=False, default=str)
        return self.truncate_text(serialized, limit)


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
    pairs together, and truncates oversized non-MCP tool outputs in prompt copies
    only; MCP tool names (``mcp_tool_names``) are supplied by the composition
    root so MCP tool results enter the model prompt complete without hidden
    preview or content truncation; checkpoint messages are never modified in place.
    Omitting ``mcp_tool_names`` (``None``) leaves MCP classification to the main
    assistant composition root; an explicit empty collection disables MCP exemptions.
    """

    _MESSAGE_OVERHEAD_TOKENS = 4
    _LOWERCASE_LETTER_DIVISOR = 3.5
    _UPPERCASE_LETTER_DIVISOR = 2.3
    _MIXED_CASE_LETTER_DIVISOR = 1.5
    _DIGIT_DIVISOR = 1.5
    _WHITESPACE_TOKENS = 0.25
    _SYMBOL_TOKENS = 1.0
    _JSON_STRUCTURAL_TOKENS = 0.5
    _JSON_STRUCTURAL_SYMBOLS = frozenset('{}[]":,')
    _ESTIMATE_CACHE_MAX_ITEMS = 4096
    _ESTIMATE_CACHE_MAX_CHARS = 32_000_000
    # Homogeneous character-class runs so CJK/punctuation runs are matched in one
    # C-level pass instead of stepping character by character in Python.
    _ESTIMATE_RUN_RE = re.compile(
        r'[A-Za-z]+|[0-9]+|[\x09-\x0d\x1c-\x20]+|[{}\[\]":,]+|'
        r'[^{}\[\]":,A-Za-z0-9\x09-\x0d\x1c-\x20]+'
    )
    _UPPER_AFTER_LOWER_RE = re.compile(r"[a-z][A-Z]")
    _JSON_STRUCTURAL_CODES = frozenset(ord(char) for char in '{}[]":,')

    def __init__(
        self,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        tool_output_max_chars: int = DEFAULT_TOOL_OUTPUT_MAX_CHARS,
        *,
        window_tokens: int | None = None,
        output_reserve_tokens: int | None = None,
        mcp_tool_names: Collection[str] | None = None,
    ) -> None:
        input_budget = BudgetAmount("CONTEXT_MAX_TOKENS", max_tokens).value
        reserve = BudgetAmount(
            "LLM_MAX_OUTPUT_TOKENS",
            DEFAULT_LLM_MAX_OUTPUT_TOKENS
            if output_reserve_tokens is None
            else output_reserve_tokens,
        ).value
        window = (
            input_budget + reserve
            if window_tokens is None
            else BudgetAmount("CONTEXT_WINDOW_TOKENS", window_tokens).value
        )
        self.check_limits(
            window_tokens=window,
            max_tokens=input_budget,
            output_reserve_tokens=reserve,
        )
        self._window_tokens = window
        self._max_tokens = input_budget
        self._output_reserve_tokens = reserve
        self._tool_output_max_chars = BudgetAmount(
            "TOOL_OUTPUT_MAX_CHARS", tool_output_max_chars
        ).value
        self._preview = ToolOutputPreview()
        self._pairing = ToolCallPairing()
        self._mcp_tool_names = None if mcp_tool_names is None else frozenset(mcp_tool_names)
        self._estimate_cache: OrderedDict[str, int] = OrderedDict()
        self._estimate_cache_chars = 0

    def is_mcp_tool_name(self, name: str | None) -> bool:
        return (
            name is not None
            and self._mcp_tool_names is not None
            and name in self._mcp_tool_names
        )

    def resolve_mcp_tool_names(self, default_names: Collection[str]) -> ContextBudget:
        """Supply composition-root MCP names when ``mcp_tool_names`` was omitted."""
        if self._mcp_tool_names is not None:
            return self
        return ContextBudget(
            max_tokens=self._max_tokens,
            tool_output_max_chars=self._tool_output_max_chars,
            window_tokens=self._window_tokens,
            output_reserve_tokens=self._output_reserve_tokens,
            mcp_tool_names=default_names,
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
        window = BudgetAmount("CONTEXT_WINDOW_TOKENS", window_tokens).value
        input_budget = BudgetAmount(input_name, max_tokens).value
        reserve = BudgetAmount("LLM_MAX_OUTPUT_TOKENS", output_reserve_tokens).value
        if input_budget + reserve > window:
            raise ContextBudgetConfigError(
                f"{input_name} + LLM_MAX_OUTPUT_TOKENS "
                f"({input_budget} + {reserve} = {input_budget + reserve}) must not "
                f"exceed CONTEXT_WINDOW_TOKENS ({window})"
            )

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

    @property
    def message_overhead_tokens(self) -> int:
        """Per-message structural token overhead used by prompt estimation."""
        return self._MESSAGE_OVERHEAD_TOKENS

    def estimate_text(self, text: str) -> int:
        if not text:
            return 0
        cached = self._estimate_cache.get(text)
        if cached is not None:
            self._estimate_cache.move_to_end(text)
            return cached
        tokens = self._estimate_text_uncached(text)
        self._estimate_cache[text] = tokens
        self._estimate_cache_chars += len(text)
        while self._estimate_cache and (
            len(self._estimate_cache) > self._ESTIMATE_CACHE_MAX_ITEMS
            or self._estimate_cache_chars > self._ESTIMATE_CACHE_MAX_CHARS
        ):
            evicted_text, _ = self._estimate_cache.popitem(last=False)
            self._estimate_cache_chars -= len(evicted_text)
        return tokens

    def _estimate_text_uncached(self, text: str) -> int:
        # Quarter-token integer units avoid floating-point drift and mirror the
        # documented divisors (3.5 = 7/2, 1.5 = 3/2, 2.3 = 23/10, 0.5 = 1/2, 0.25 = 1/4).
        quarters = 0
        for match in self._ESTIMATE_RUN_RE.finditer(text):
            run = match.group(0)
            code = ord(run[0])
            length = len(run)
            if 65 <= code <= 90 or 97 <= code <= 122:
                if run.islower():
                    quarters += 4 * ((2 * length + 6) // 7)
                elif self._UPPER_AFTER_LOWER_RE.search(run) is not None:
                    quarters += 4 * ((2 * length + 2) // 3)
                else:
                    quarters += 4 * ((10 * length + 22) // 23)
            elif 48 <= code <= 57:
                quarters += 4 * ((2 * length + 2) // 3)
            elif code in self._JSON_STRUCTURAL_CODES:
                quarters += 2 * length
            elif code == 32 or 9 <= code <= 13 or 28 <= code <= 31:
                quarters += length
            else:
                quarters += 4 * length
        return max(1, (quarters + 3) // 4)

    def estimate_message(self, message: AnyMessage) -> int:
        tokens = self._MESSAGE_OVERHEAD_TOKENS + self.estimate_text(
            MessageText(message.content).value
        )
        if isinstance(message, AIMessage) and message.tool_calls:
            tokens += self.estimate_text(
                json.dumps(message.tool_calls, ensure_ascii=False, default=str)
            )
        return tokens

    def estimate_prompt_tokens(
        self,
        system_prompt: str,
        schemas: Sequence[dict[str, Any]],
        messages: Sequence[AnyMessage],
    ) -> int:
        """Estimate total input tokens including system block, tool schemas and body."""
        extra = self.estimate_text(
            json.dumps(list(schemas), ensure_ascii=False, default=str)
        )
        system = self._MESSAGE_OVERHEAD_TOKENS + self.estimate_text(system_prompt)
        body = sum(
            self.estimate_message(message)
            for message in messages
            if not isinstance(message, SystemMessage)
        )
        return system + extra + body

    def truncate_text(self, text: str, max_chars: int) -> str:
        return self._preview.truncate_text(text, max_chars)

    def truncate_tool_output(
        self,
        payload: Any,
        *,
        tool: str,
        pinned: dict[str, Any] | None = None,
    ) -> str:
        return self._preview.render(
            payload,
            limit=self._tool_output_max_chars,
            tool=tool,
            pinned=pinned,
        )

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
        system_prompt = self.fit_system_prompt(system_prompt, available - reserve)
        system_tokens = self._MESSAGE_OVERHEAD_TOKENS + self.estimate_text(system_prompt)
        remaining = max(0, available - system_tokens)
        selected: list[list[AnyMessage]] = []
        for block in reversed(blocks):
            if not selected:
                block_tokens = self._block_tokens(block)
                if block_tokens > remaining:
                    adjusted = self._truncate_block(block, remaining)
                    selected.append(adjusted)
                    if adjusted != block:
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

    def normalize_tool_outputs(
        self, messages: Sequence[AnyMessage]
    ) -> list[AnyMessage]:
        """Return prompt copies with oversized non-MCP tool outputs shortened."""
        return self._normalize(messages)[0]

    def _normalize(self, messages: Sequence[AnyMessage]) -> tuple[list[AnyMessage], int]:
        normalized: list[AnyMessage] = []
        truncated = 0
        for message in messages:
            if isinstance(message, ToolMessage):
                text = MessageText(message.content).value
                preview = self._prompt_tool_content(message, text)
                if preview != text:
                    normalized.append(message.model_copy(update={"content": preview}))
                    truncated += 1
                    continue
            normalized.append(message)
        return normalized, truncated

    def _prompt_tool_content(self, message: ToolMessage, text: str) -> str:
        if self.is_mcp_tool_name(message.name):
            return text
        if len(text) <= self._tool_output_max_chars:
            return text
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return self.truncate_text(text, self._tool_output_max_chars)
        if not isinstance(payload, dict):
            return self.truncate_text(text, self._tool_output_max_chars)
        declarations = payload.get("mcp_declarations")
        pinned = (
            {"mcp_declarations": declarations}
            if isinstance(declarations, list) and declarations
            else None
        )
        payload_tool = payload.get("tool")
        tool = message.name or (payload_tool if isinstance(payload_tool, str) else "")
        return self.truncate_tool_output(payload, tool=tool, pinned=pinned)

    def _blocks(self, messages: Sequence[AnyMessage]) -> list[list[AnyMessage]]:
        blocks: list[list[AnyMessage]] = []
        for message in messages:
            if isinstance(message, SystemMessage):
                continue
            if isinstance(message, ToolMessage):
                if blocks and self._pairing.accepts_tool_result(blocks[-1][0], message):
                    blocks[-1].append(message)
                continue
            blocks.append([message])
        paired: list[list[AnyMessage]] = []
        for block in blocks:
            turn = self._pairing.pair(block)
            if turn is None:
                continue
            tail = block[1:]
            paired.append([turn.head, *(tail[index] for index in turn.result_indices)])
        return paired

    def _block_tokens(self, block: Sequence[AnyMessage]) -> int:
        return sum(self.estimate_message(message) for message in block)

    def fit_system_prompt(self, system_prompt: str, limit_tokens: int) -> str:
        """Shorten a system prompt so it fits within the given token allowance."""
        budget = max(1, limit_tokens - self._MESSAGE_OVERHEAD_TOKENS)
        if self.estimate_text(system_prompt) <= budget:
            return system_prompt
        return self.truncate_text_to_tokens(system_prompt, budget)

    def truncate_text_to_tokens(self, text: str, max_tokens: int) -> str:
        """Truncate text at the longest prefix that fits the token allowance."""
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

    def _truncate_block(self, block: list[AnyMessage], token_limit: int) -> list[AnyMessage]:
        head = block[0]
        if len(block) == 1:
            if isinstance(head, ToolMessage) and self.is_mcp_tool_name(head.name):
                return [head]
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
            if isinstance(tool_message, ToolMessage) and self.is_mcp_tool_name(tool_message.name):
                truncated.append(tool_message)
                continue
            budget = max(0, per_tool - self._MESSAGE_OVERHEAD_TOKENS)
            truncated.append(self._with_truncated_content(tool_message, budget))
        return truncated

    def _with_truncated_content(self, message: AnyMessage, token_budget: int) -> AnyMessage:
        text = MessageText(message.content).value
        shortened = self.truncate_text_to_tokens(text, token_budget)
        if shortened == text:
            return message
        return message.model_copy(update={"content": shortened})


class ToolResultRetention:
    """Bounds complete tool results kept in conversation checkpoints.

    The raw archive remains the authoritative complete record. While the serialized
    result fits both ``max_result_chars`` (single result) and ``max_session_chars``
    (tool content already retained in the session checkpoint), the checkpoint
    ``ToolMessage`` keeps the complete result so a later prompt built with a larger
    budget can use more of it. Over either cap, the stored message becomes a bounded
    JSON preview envelope with ``truncated: true``, ``reason`` and, when known, the
    raw archive ``raw_record_id``; if no session budget remains, only the envelope
    metadata is kept. Tool results persisted before this policy already lost their
    full content in the checkpoint and are never reconstructed from the archive.
    """

    _RESULT_LIMIT_REASON = "checkpoint_result_limit"
    _SESSION_LIMIT_REASON = "checkpoint_session_limit"

    def __init__(
        self,
        max_result_chars: int = DEFAULT_CHECKPOINT_TOOL_RESULT_MAX_CHARS,
        max_session_chars: int = DEFAULT_CHECKPOINT_SESSION_TOOL_RESULT_MAX_CHARS,
    ) -> None:
        self._max_result_chars = BudgetAmount(
            "TOOL_RESULT_CHECKPOINT_MAX_CHARS", max_result_chars
        ).value
        self._max_session_chars = BudgetAmount(
            "TOOL_RESULT_SESSION_MAX_CHARS", max_session_chars
        ).value
        if self._max_session_chars < self._max_result_chars:
            raise ContextBudgetConfigError(
                "TOOL_RESULT_SESSION_MAX_CHARS "
                f"({self._max_session_chars}) must not be less than "
                f"TOOL_RESULT_CHECKPOINT_MAX_CHARS ({self._max_result_chars})"
            )
        self._preview = ToolOutputPreview()

    @property
    def max_result_chars(self) -> int:
        """Per-result cap for a complete tool result stored in a checkpoint."""
        return self._max_result_chars

    @property
    def max_session_chars(self) -> int:
        """Session-wide cap for complete tool results stored in checkpoints."""
        return self._max_session_chars

    def stored_content(
        self,
        payload: Any,
        *,
        tool: str,
        session_used_chars: int = 0,
        pinned: dict[str, Any] | None = None,
        raw_record_id: str | None = None,
    ) -> str:
        serialized = self._preview.serialize(payload)
        used = max(0, session_used_chars)
        remaining = max(0, self._max_session_chars - used)
        if (
            len(serialized) <= self._max_result_chars
            and used + len(serialized) <= self._max_session_chars
        ):
            return serialized
        limit = min(self._max_result_chars, remaining)
        reason = (
            self._RESULT_LIMIT_REASON
            if self._max_result_chars <= remaining
            else self._SESSION_LIMIT_REASON
        )
        metadata: dict[str, Any] = {"reason": reason}
        if raw_record_id is not None:
            metadata["raw_record_id"] = str(raw_record_id)
        return self._preview.render(
            payload,
            limit=limit,
            tool=tool,
            pinned=pinned,
            metadata=metadata,
            allow_metadata_overflow=True,
        )

    def used_chars(self, messages: Sequence[Any]) -> int:
        total = 0
        for message in messages:
            if isinstance(message, ToolMessage):
                total += len(MessageText(message.content).value)
        return total
