from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import NAMESPACE_DNS, UUID, uuid5

from langchain_core.messages import AnyMessage, HumanMessage

from runtime.app.archive.model import ArchiveRecord
from runtime.app.context import ContextBudgetConfigError

PROJECTION_NAMESPACE = uuid5(NAMESPACE_DNS, "sextans.context-projection")
DEFAULT_TRIGGER_FRACTION = 0.70
DEFAULT_TAIL_FRACTION = 0.20


class CompactionConfigError(ContextBudgetConfigError):
    """Raised when an automatic context compaction setting is invalid."""


class CompactionForbidden(Exception):
    """Raised when a manual compaction target is outside caller authorization."""


class CompactionSessionNotFound(Exception):
    """Raised when the requested research task session does not exist or mismatches."""


class CompactionTargetNotFound(Exception):
    """Raised when the requested teammate or execution thread does not exist."""


@dataclass(frozen=True)
class CompactionConfig:
    """Validated configuration for deterministic projection compaction."""

    trigger_fraction: float = DEFAULT_TRIGGER_FRACTION
    tail_fraction: float = DEFAULT_TAIL_FRACTION
    sync_p95_target_ms: int = 500
    failure_threshold: int = 3

    def __post_init__(self) -> None:
        trigger = self._ratio("COMPACT_TRIGGER_FRACTION", self.trigger_fraction)
        tail = self._ratio("COMPACT_TAIL_FRACTION", self.tail_fraction)
        if trigger > 1.0:
            raise CompactionConfigError(
                f"COMPACT_TRIGGER_FRACTION must be in (0, 1], got {trigger!r}"
            )
        if tail >= trigger:
            raise CompactionConfigError(
                "COMPACT_TAIL_FRACTION must be strictly less than "
                f"COMPACT_TRIGGER_FRACTION ({tail!r} >= {trigger!r})"
            )
        self._positive_int("COMPACT_SYNC_P95_TARGET_MS", self.sync_p95_target_ms)
        self._positive_int("COMPACT_FAILURE_THRESHOLD", self.failure_threshold)

    @staticmethod
    def _ratio(name: str, value: float) -> float:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise CompactionConfigError(
                f"{name} must be a finite number greater than 0, got {value!r}"
            )
        return float(value)

    @staticmethod
    def _positive_int(name: str, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise CompactionConfigError(
                f"{name} must be a positive integer, got {value!r}"
            )


@dataclass(frozen=True)
class CompactionScope:
    """Identity of one compactable execution thread within a research task."""

    session_id: UUID
    thread_id: str
    actor_kind: str
    actor_id: str


@dataclass(frozen=True)
class ProjectionSlot:
    """One materialized projection slot derived from canonical records."""

    slot_key: str
    slot_order: int
    body: str
    token_count: int
    record_ids: tuple[UUID, ...]
    from_seq: int
    to_seq: int


@dataclass(frozen=True)
class ContextProjection:
    """Deterministic, SQL-persisted projection of covered checkpoint history."""

    projection_id: UUID
    session_id: UUID
    thread_id: str
    actor_kind: str
    actor_id: str
    from_seq: int
    to_seq: int
    tail_start_sequence: int | None
    tail_start_message_id: str | None
    last_covered_message_id: str | None
    covered_message_ids: tuple[str, ...]
    kept_message_ids: tuple[str, ...]
    head_opening: str
    content_text: str
    content_hash: str
    algorithm_version: str
    trigger_source: str
    token_count: int
    tokens_before: int
    tokens_after: int
    replaced_record_ids: tuple[UUID, ...]
    audit_metadata: dict[str, Any]

    def __post_init__(self) -> None:
        if not (1 <= self.from_seq <= self.to_seq):
            raise ValueError(
                f"projection coverage range must satisfy 1 <= from_seq <= to_seq, "
                f"got {self.from_seq}..{self.to_seq}"
            )
        if self.trigger_source not in ("auto", "manual"):
            raise ValueError(f"unknown compaction trigger source {self.trigger_source!r}")
        if not self.content_hash or not self.algorithm_version:
            raise ValueError("projection requires content hash and algorithm version")
        if not self.thread_id:
            raise ValueError("projection requires a non-empty thread_id")

    @property
    def covered_count(self) -> int:
        return len(self.covered_message_ids)

    def to_message(self) -> AnyMessage:
        return HumanMessage(
            content=self.content_text,
            id=f"projection:{self.projection_id}",
            additional_kwargs={
                "derived_context": True,
                "projection_id": str(self.projection_id),
                "content_hash": self.content_hash,
                "algorithm_version": self.algorithm_version,
                "from_seq": self.from_seq,
                "to_seq": self.to_seq,
            },
        )

    @staticmethod
    def compacted_record_id(
        projection_id: UUID,
        trigger_source: str = "auto",
        focus: str | None = None,
    ) -> UUID:
        if trigger_source == "auto" and focus is None:
            suffix = f"context.compacted:{projection_id}"
        else:
            suffix = f"context.compacted:{projection_id}:{trigger_source}:{focus or ''}"
        return uuid5(PROJECTION_NAMESPACE, suffix)

    def locate_tail(self, messages: Sequence[AnyMessage]) -> int | None:
        """Return the checkpoint index where retained tail starts, or None if stale."""
        if self.tail_start_message_id is None:
            return None
        index = next(
            (
                position
                for position, message in enumerate(messages)
                if message.id == self.tail_start_message_id
            ),
            None,
        )
        if index is None:
            return None
        if (
            self.last_covered_message_id is not None
            and index > 0
            and messages[index - 1].id != self.last_covered_message_id
        ):
            return None
        return index


@dataclass(frozen=True)
class CompactionView:
    """Model-bound context view assembled from system block, projection and tail."""

    system_prompt: str
    messages: list[AnyMessage]
    projection: ContextProjection
    compacted_now: bool
    fallback_view: str | None = None


@dataclass(frozen=True)
class CompactionCircuit:
    """Per-thread consecutive failure counter and auto-compaction circuit breaker."""

    thread_id: str
    consecutive_failures: int = 0
    circuit_open: bool = False
    failure_watermark: int = 0
    failure_input_count: int = 0
    failure_attempts: int = 0
    last_reason_code: str = ""

    def record_failure(
        self,
        *,
        reason_code: str,
        watermark: int,
        input_count: int,
        threshold: int,
    ) -> CompactionCircuit:
        consecutive = self.consecutive_failures + 1
        return replace(
            self,
            consecutive_failures=consecutive,
            circuit_open=self.circuit_open or consecutive >= threshold,
            failure_watermark=max(self.failure_watermark, watermark),
            failure_input_count=max(self.failure_input_count, input_count),
            failure_attempts=self.failure_attempts + 1,
            last_reason_code=reason_code,
        )

    def record_success(self) -> CompactionCircuit:
        return replace(
            self,
            consecutive_failures=0,
            circuit_open=False,
            last_reason_code="",
        )

    def watermark_advanced(self, watermark: int, input_count: int) -> bool:
        return (
            watermark > self.failure_watermark
            or input_count > self.failure_input_count
        )

    def recovered(self) -> CompactionCircuit:
        return replace(
            self,
            consecutive_failures=0,
            circuit_open=False,
            failure_watermark=0,
            failure_input_count=0,
            last_reason_code="",
        )

    def gate(
        self,
        *,
        trigger_source: str,
        watermark: int,
        input_count: int,
    ) -> CircuitGate:
        if trigger_source == "manual" or not self.circuit_open:
            return CircuitGate(allowed=True, recovered=False, circuit=self)
        if self.watermark_advanced(watermark, input_count):
            return CircuitGate(
                allowed=True, recovered=True, circuit=self.recovered()
            )
        return CircuitGate(allowed=False, recovered=False, circuit=self)

    @staticmethod
    def failure_record_id(thread_id: str, failure_attempts: int) -> UUID:
        suffix = f"context.compaction.failed:{thread_id}:{failure_attempts}"
        return uuid5(PROJECTION_NAMESPACE, suffix)


@dataclass(frozen=True)
class CircuitGate:
    """Decision for a circuit-guarded compaction attempt."""

    allowed: bool
    recovered: bool
    circuit: CompactionCircuit


@dataclass(frozen=True)
class TailSelection:
    """Selected verbatim tail and watermark boundary in checkpoint messages."""

    tail_start_index: int
    tail_messages: list[AnyMessage]


@dataclass(frozen=True)
class CompactionAttempt:
    """One compaction attempt context shared by fallback and failure audit."""

    state: dict[str, Any]
    scope: CompactionScope
    circuit: CompactionCircuit
    active: ContextProjection | None
    messages: list[AnyMessage]
    fitted_system: str
    schemas: list[dict[str, Any]]
    trigger_source: str = "auto"
    focus: str | None = None
    started: float = 0.0


@dataclass(frozen=True)
class ProjectionBuildInput:
    """Deterministic inputs for building one context projection."""

    scope: CompactionScope
    opening_message: AnyMessage | None
    opening_record_id: UUID | None
    opening_sequence: int | None
    covered_messages: tuple[AnyMessage, ...]
    tail_message_ids: tuple[str, ...]
    tail_start_message_id: str | None
    tail_start_sequence: int | None
    last_covered_message_id: str | None
    from_seq: int
    to_seq: int
    replaced_record_ids: tuple[UUID, ...]
    seq_by_record: dict[UUID, int]
    trigger_source: str = "auto"
    archive_records: tuple[ArchiveRecord, ...] = ()
    position_record_ids: dict[int, UUID] = field(default_factory=dict)


@dataclass(frozen=True)
class CoveredSource:
    """One canonical archive record matched to a covered checkpoint message."""

    record: ArchiveRecord
    origin: str


@dataclass(frozen=True)
class LedgerEntry:
    """Latest statement for one constraint/decision/goal slot with provenance."""

    slot_key: str
    category: str
    label: str
    body: str
    raw_record_id: UUID
    sequence: int


@dataclass(frozen=True)
class EvidenceEntry:
    """One evidence excerpt from a full tool result or message with provenance."""

    excerpt: str
    origin: str
    raw_record_id: UUID
    sequence: int


class CanonicalRecordFilter:
    """Domain rule for which canonical archive payloads carry original content."""

    CONTENT_KINDS = ("user.input", "message.input", "tool.result", "model.response")

    def is_content_record(
        self, record: ArchiveRecord, actor_kind: str, actor_id: str
    ) -> bool:
        return (
            record.kind in self.CONTENT_KINDS
            and record.kind != "model.request"
            and record.actor.kind == actor_kind
            and record.actor.id == actor_id
        )

    def select_content(
        self,
        records: Sequence[ArchiveRecord],
        *,
        actor_kind: str,
        actor_id: str,
        record_ids: Sequence[UUID],
        tool_call_ids: Sequence[str],
        to_seq: int,
    ) -> list[ArchiveRecord]:
        wanted_ids = set(record_ids)
        wanted_calls = set(tool_call_ids)
        selected: list[ArchiveRecord] = []
        for record in records:
            if not self.is_content_record(record, actor_kind, actor_id):
                continue
            if record.id in wanted_ids:
                selected.append(record)
                continue
            call_id = self.tool_call_id(record)
            if (
                record.kind == "tool.result"
                and call_id is not None
                and call_id in wanted_calls
                and record.sequence <= to_seq
            ):
                selected.append(record)
        selected.sort(key=lambda item: (item.sequence, str(item.id)))
        return selected

    def tool_call_id(self, record: ArchiveRecord) -> str | None:
        payload = record.payload
        if not isinstance(payload, dict):
            return None
        direct = payload.get("tool_call_id")
        if isinstance(direct, str) and direct:
            return direct
        message = payload.get("message")
        if isinstance(message, dict):
            nested = message.get("tool_call_id")
            if isinstance(nested, str) and nested:
                return nested
        return None


class UnknownAlgorithmVersionError(ValueError):
    """Raised when a projection algorithm version is not registered."""


class CandidateBuildError(ValueError):
    """Raised when no valid candidate projection can be built for a triggered window."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class ProjectionRebuildError(ValueError):
    """Raised when a projection cannot be rebuilt or verified from the archive."""


@dataclass(frozen=True)
class RebuildRequest:
    """Rebuild one projection window for one session and execution thread."""

    session_id: UUID
    thread_id: str
    from_seq: int
    to_seq: int
    actor_kind: str = "main_assistant"
    actor_id: str = "main"
    algorithm_version: str | None = None
    activate: bool = False
    tail_start_message_id: str | None = None
    tail_start_sequence: int | None = None
    kept_message_ids: tuple[str, ...] = ()
    trigger_source: str = "auto"

    def __post_init__(self) -> None:
        if self.from_seq < 1 or self.to_seq < self.from_seq:
            raise ValueError(
                f"rebuild range must satisfy 1 <= from_seq <= to_seq, "
                f"got {self.from_seq}..{self.to_seq}"
            )
        if not self.thread_id or not self.actor_kind or not self.actor_id:
            raise ValueError("rebuild requires non-empty thread_id and actor identity")
        if self.trigger_source not in ("auto", "manual"):
            raise ValueError(f"unknown compaction trigger source {self.trigger_source!r}")


@dataclass(frozen=True)
class RebuildResult:
    """Outcome of one idempotent projection rebuild."""

    projection: ContextProjection
    inserted: bool
    activated: bool
    dry_run: bool = False


@dataclass(frozen=True)
class BackfillRequest:
    """Repeatable projection backfill for one session and execution thread."""

    session_id: UUID
    thread_id: str
    ranges: tuple[tuple[int, int], ...] = ()
    actor_kind: str = "main_assistant"
    actor_id: str = "main"
    algorithm_version: str | None = None
    activate: bool = False
    dry_run: bool = False

    def __post_init__(self) -> None:
        for start, end in self.ranges:
            if start < 1 or end < start:
                raise ValueError(
                    f"backfill range must satisfy 1 <= from_seq <= to_seq, "
                    f"got {start}..{end}"
                )
        if not self.thread_id or not self.actor_kind or not self.actor_id:
            raise ValueError("backfill requires non-empty thread_id and actor identity")
        if self.dry_run and self.activate:
            raise ValueError("dry_run backfill cannot activate projections")


@dataclass(frozen=True)
class RebuildBatchResult:
    """Outcome of a repeatable backfill run for one target algorithm version."""

    algorithm_version: str
    results: tuple[RebuildResult, ...]
    dry_run: bool = False
