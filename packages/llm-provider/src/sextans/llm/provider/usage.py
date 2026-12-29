from __future__ import annotations

from typing import Any

from sextans.llm.provider.messages import TokenUsage


class TokenUsageFields:
    """Reads TokenUsage from a protocol's prompt/completion field names."""

    def __init__(self, prompt_field: str, completion_field: str) -> None:
        self._prompt_field = prompt_field
        self._completion_field = completion_field

    def read(self, raw: Any) -> TokenUsage | None:
        if not isinstance(raw, dict):
            return None
        return TokenUsage(
            prompt_tokens=raw.get(self._prompt_field),
            completion_tokens=raw.get(self._completion_field),
        )
