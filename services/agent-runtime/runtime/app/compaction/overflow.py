from __future__ import annotations

from collections import deque
from typing import Any


class ProviderOverflowPolicy:
    """Domain rule recognizing provider context-window overflow across error wrappers."""

    _CODE_TOKENS = frozenset(
        {
            "context_length_exceeded",
            "context_window_exceeded",
            "context_overflow",
            "prompt_too_long",
            "input_too_long",
            "model_context_window_exceeded",
        }
    )
    _MARKERS = (
        "context_length_exceeded",
        "context_window_exceeded",
        "maximum context length",
        "maximum context window",
        "prompt is too long",
        "prompt too long",
        "context overflow",
    )

    def is_context_overflow(self, exc: BaseException) -> bool:
        queue: deque[BaseException] = deque([exc])
        seen: set[int] = {id(exc)}
        inspected = 0
        while queue and inspected < 32:
            node = queue.popleft()
            inspected += 1
            for attr in ("code", "error_code"):
                value: Any = getattr(node, attr, None)
                if isinstance(value, str) and self._text_matches(value.lower()):
                    return True
            if self._text_matches(str(node).lower()):
                return True
            for candidate in (
                node.__cause__,
                node.__context__,
                getattr(node, "cause", None),
            ):
                if isinstance(candidate, BaseException) and id(candidate) not in seen:
                    seen.add(id(candidate))
                    queue.append(candidate)
        return False

    def _text_matches(self, text: str) -> bool:
        if any(marker in text for marker in self._MARKERS):
            return True
        code_only = text.strip()
        if code_only in self._CODE_TOKENS:
            return True
        context_phrase = "context length" in text or "context window" in text
        overflow_verb = (
            "exceed" in text or "too long" in text or "overflow" in text
        )
        if context_phrase and overflow_verb:
            return True
        input_phrase = "input token count" in text or "too many input tokens" in text
        return input_phrase and "exceed" in text
