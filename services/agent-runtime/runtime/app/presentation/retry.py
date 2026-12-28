from __future__ import annotations

import json
from typing import Any

from sextans.contracts import INTERFACE_TOOL_NAME

DEFAULT_MAX_CONSECUTIVE_DENIALS = 3
DEFAULT_MAX_TURN_DENIALS = 10


class PresentationDenialCounter:
    """Counts presentation denials within one user turn.

    Consecutive denials track the unbroken rejection streak (reset by an allowed or
    downgraded presentation outcome); turn denials accumulate across the whole user
    turn. Both reset when a new user message starts a new turn. Pure domain logic.
    """

    def __init__(
        self,
        *,
        max_consecutive: int = DEFAULT_MAX_CONSECUTIVE_DENIALS,
        max_per_turn: int = DEFAULT_MAX_TURN_DENIALS,
    ) -> None:
        self._max_consecutive = max_consecutive
        self._max_per_turn = max_per_turn
        self._consecutive = 0
        self._total = 0

    @classmethod
    def from_messages(
        cls,
        messages: Any,
        *,
        max_consecutive: int = DEFAULT_MAX_CONSECUTIVE_DENIALS,
        max_per_turn: int = DEFAULT_MAX_TURN_DENIALS,
    ) -> PresentationDenialCounter:
        counter = cls(max_consecutive=max_consecutive, max_per_turn=max_per_turn)
        for message in counter._current_turn_messages(messages):
            if str(getattr(message, "type", "") or "") != "tool":
                continue
            if str(getattr(message, "name", "") or "") != INTERFACE_TOOL_NAME:
                continue
            counter.record(counter._is_denial_message(getattr(message, "content", "")))
        return counter

    @property
    def interrupted(self) -> bool:
        return self._consecutive >= self._max_consecutive or self._total >= self._max_per_turn

    @property
    def consecutive(self) -> int:
        return self._consecutive

    @property
    def total(self) -> int:
        return self._total

    def record(self, denied: bool) -> bool:
        if denied:
            self._consecutive += 1
            self._total += 1
        else:
            self._consecutive = 0
        return self.interrupted

    def _current_turn_messages(self, messages: Any) -> list[Any]:
        items = list(messages or ())
        last_human = -1
        for index, message in enumerate(items):
            if str(getattr(message, "type", "") or "") == "human":
                last_human = index
        return items[last_human + 1 :]

    def _is_denial_message(self, content: Any) -> bool:
        if not isinstance(content, str):
            return False
        try:
            data = json.loads(content)
        except (ValueError, TypeError):
            return False
        return isinstance(data, dict) and data.get("decision") == "deny"
