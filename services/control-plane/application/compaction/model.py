from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

# 系统默认与回退值：压缩阈值 70%、保留比例 20%（ADR-0025）。
DEFAULT_TRIGGER_FRACTION = 0.70
DEFAULT_TAIL_FRACTION = 0.20
# 模型上下文窗口与输出预留的系统默认值，与 agent-runtime 保持一致。
DEFAULT_CONTEXT_WINDOW_TOKENS = 32000
DEFAULT_OUTPUT_RESERVE_TOKENS = 8000
EDITABLE_FIELDS = ("trigger_fraction", "tail_fraction")
READ_ONLY_FIELDS = {
    "input_budget_tokens": "输入预算",
    "output_reserve_tokens": "输出预留",
    "context_window_tokens": "上下文窗口",
}


class CompactionSettingsError(Exception):
    pass


class InvalidCompactionSettings(CompactionSettingsError):
    """A rejected compaction setting; the message is the Chinese user-facing reason."""


class InvalidContextBudget(ValueError):
    """The deployment context window, output reserve and input budget are inconsistent."""


@dataclass(frozen=True)
class CompactionSetting:
    """One user's compaction fractions; shared by every research task they own."""

    trigger_fraction: float
    tail_fraction: float
    updated_at: datetime | None = None

    @classmethod
    def default(cls) -> CompactionSetting:
        return cls(trigger_fraction=DEFAULT_TRIGGER_FRACTION, tail_fraction=DEFAULT_TAIL_FRACTION)

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> CompactionSetting:
        for name, label in READ_ONLY_FIELDS.items():
            if name in payload:
                raise InvalidCompactionSettings(f"{label}为只读，不可修改")
        if set(payload) - set(EDITABLE_FIELDS):
            raise InvalidCompactionSettings("只支持修改压缩阈值与保留比例")
        trigger = cls._fraction(payload.get("trigger_fraction"), "压缩阈值")
        tail = cls._fraction(payload.get("tail_fraction"), "保留比例")
        if tail >= trigger:
            raise InvalidCompactionSettings("保留比例必须小于压缩阈值")
        return cls(trigger_fraction=trigger, tail_fraction=tail)

    @staticmethod
    def _fraction(value: object, label: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidCompactionSettings(f"{label}必须是数值")
        number = float(value)
        if not math.isfinite(number):
            raise InvalidCompactionSettings(f"{label}必须是有限数值")
        if number <= 0:
            raise InvalidCompactionSettings(f"{label}必须大于 0")
        if number > 1:
            raise InvalidCompactionSettings(f"{label}必须不超过 1")
        return number


@dataclass(frozen=True)
class ContextBudget:
    """Read-only deployment limits shown with the user's compaction setting."""

    context_window_tokens: int
    output_reserve_tokens: int
    input_budget_tokens: int

    def __post_init__(self) -> None:
        self._positive("CONTEXT_WINDOW_TOKENS", self.context_window_tokens)
        self._positive("LLM_MAX_OUTPUT_TOKENS", self.output_reserve_tokens)
        self._positive("CONTEXT_MAX_TOKENS", self.input_budget_tokens)
        total = self.input_budget_tokens + self.output_reserve_tokens
        if total > self.context_window_tokens:
            raise InvalidContextBudget(
                "CONTEXT_MAX_TOKENS + LLM_MAX_OUTPUT_TOKENS "
                f"({self.input_budget_tokens} + {self.output_reserve_tokens} = {total}) "
                f"must not exceed CONTEXT_WINDOW_TOKENS ({self.context_window_tokens})"
            )

    @staticmethod
    def _positive(name: str, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise InvalidContextBudget(f"{name} must be a positive integer, got {value!r}")
