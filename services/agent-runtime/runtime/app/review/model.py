from __future__ import annotations

from collections.abc import Iterable, Mapping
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
class SolveRunReference:
    """Typed citation of one formal solve run in a planning report reference."""

    tool_call_id: Any = None
    run_id: str = ""

    @classmethod
    def from_raw(cls, raw: Any) -> SolveRunReference:
        if not isinstance(raw, Mapping):
            return cls()
        return cls(
            tool_call_id=raw.get("tool_call_id"),
            run_id=str(raw.get("run_id") or ""),
        )

    @property
    def has_tool_call_id(self) -> bool:
        return bool(self.tool_call_id)

    def in_flight(self, in_flight_ids: frozenset[str]) -> bool:
        return self.tool_call_id is not None and str(self.tool_call_id) in in_flight_ids


@dataclass(frozen=True)
class SolveRunRecord:
    """Confirmed formal solve record projected from authoritative session facts."""

    tool_call_id: str
    run_id: str

    @classmethod
    def from_raw(cls, raw: Any) -> SolveRunRecord | None:
        if not isinstance(raw, Mapping) or raw.get("tool_call_id") is None:
            return None
        return cls(
            tool_call_id=str(raw.get("tool_call_id")),
            run_id=str(raw.get("run_id") or ""),
        )

    def matches_run(self, run_id: str) -> bool:
        return self.run_id == run_id


@dataclass(frozen=True)
class ConfirmedSolveIndex:
    """Lookup index of confirmed solve records keyed by tool_call_id."""

    records_by_tool_call: Mapping[str, SolveRunRecord]

    @classmethod
    def from_rows(cls, rows: Iterable[Any]) -> ConfirmedSolveIndex:
        indexed: dict[str, SolveRunRecord] = {}
        for item in rows:
            record = SolveRunRecord.from_raw(item)
            if record is not None:
                indexed[record.tool_call_id] = record
        return cls(records_by_tool_call=indexed)

    def resolve(self, ref: SolveRunReference) -> SolveRunRecord | None:
        if not ref.has_tool_call_id:
            return None
        return self.records_by_tool_call.get(str(ref.tool_call_id))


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
