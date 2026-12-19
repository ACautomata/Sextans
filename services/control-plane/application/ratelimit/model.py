from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class RateLimitRule:
    name: str
    limit: int
    window_seconds: int


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    remaining: int
    retry_after: int


class SlidingWindowLimiter(Protocol):
    def hit(
        self, rule: RateLimitRule, key: str, now: float | None = None
    ) -> RateLimitDecision: ...
