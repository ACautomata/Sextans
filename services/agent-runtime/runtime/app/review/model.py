from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sextans.contracts import ReviewDecision, ReviewMode

REVIEW_CLASSIFIER_MARKER = "REVIEW_CLASSIFIER_V1"


@dataclass(frozen=True)
class ReviewRequest:
    tool_call_id: str
    tool_name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class ReviewContext:
    tenant_id: str
    user_id: str
    session_id: str
    active_skills: tuple[str, ...]
    allowed_tools: tuple[str, ...] | None = None
    actor_kind: str = "main_assistant"
    review_mode: str = ReviewMode.AUTO.value
    allowed_data_scopes: frozenset[str] = frozenset({"tenant"})
    allowed_corpus_ids: frozenset[str] | None = None
    recent_call_times: tuple[datetime, ...] = ()
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    max_calls_per_window: int = 30
    window_seconds: int = 60
    max_tool_calls: int | None = None
    batch_tool_calls: tuple[Mapping[str, Any], ...] = ()
    confirmed_solve_runs: tuple[Mapping[str, Any], ...] = ()
    in_flight_solve_tool_call_ids: frozenset[str] = frozenset()
    solve_records_loaded: bool = True
    team_tasks: tuple[Mapping[str, Any], ...] = ()
    team_tasks_loaded: bool = True
    verified_planning_report_ids: frozenset[str] = frozenset()


@dataclass(frozen=True)
class RuleViolation:
    rule: str
    code: str
    message: str
    retryable: bool = False


@dataclass(frozen=True)
class RuleEvaluation:
    violations: tuple[RuleViolation, ...]

    @property
    def allowed(self) -> bool:
        return not self.violations

    @property
    def primary(self) -> RuleViolation | None:
        return self.violations[0] if self.violations else None


@dataclass(frozen=True)
class ClassifierVerdict:
    decision: ReviewDecision
    reason: str


@dataclass(frozen=True)
class ReviewOutcome:
    decision: ReviewDecision
    reason: str
    rule: str
    code: str | None = None
    source: str = "rules"
