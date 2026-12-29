from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from runtime.app.archive.model import ArchiveRecord
from runtime.app.compaction.model import (
    CanonicalRecordFilter,
    CompactionCircuit,
    ContextProjection,
    ProjectionSlot,
)
from runtime.app.compaction.ports import (
    ArchiveRecordLister,
    ArchiveSequenceLookup,
    CanonicalContentReader,
)


class ProjectionRepository(Protocol):
    """Append-only projection storage with a per-thread active pointer."""

    async def save_candidate(
        self,
        projection: ContextProjection,
        slots: tuple[ProjectionSlot, ...],
    ) -> ContextProjection: ...

    async def get_projection(self, projection_id: UUID) -> ContextProjection | None: ...

    async def get_active(self, thread_id: str) -> ContextProjection | None: ...

    async def activate(self, thread_id: str, projection_id: UUID) -> None: ...

    async def restore_previous_active(
        self,
        thread_id: str,
        projection_id: UUID,
        previous: ContextProjection | None,
    ) -> None: ...

    async def list_projections(self, thread_id: str) -> list[ContextProjection]: ...

    async def slots_for(self, projection_id: UUID) -> tuple[ProjectionSlot, ...]: ...

    async def load_circuit(self, thread_id: str) -> CompactionCircuit | None: ...

    async def save_circuit(self, circuit: CompactionCircuit) -> None: ...


class InMemoryProjectionRepository:
    """In-memory projection store with append-only rows and monotonic activation."""

    def __init__(self) -> None:
        self._rows: dict[UUID, tuple[ContextProjection, tuple[ProjectionSlot, ...]]] = {}
        self._active: dict[str, UUID] = {}
        self._order: dict[UUID, int] = {}
        self._sequence = 0
        self._circuits: dict[str, CompactionCircuit] = {}

    async def save_candidate(
        self,
        projection: ContextProjection,
        slots: tuple[ProjectionSlot, ...],
    ) -> ContextProjection:
        existing = self._rows.get(projection.projection_id)
        if existing is not None:
            return existing[0]
        self._sequence += 1
        self._order[projection.projection_id] = self._sequence
        self._rows[projection.projection_id] = (projection, slots)
        return projection

    async def get_projection(self, projection_id: UUID) -> ContextProjection | None:
        row = self._rows.get(projection_id)
        return row[0] if row is not None else None

    async def get_active(self, thread_id: str) -> ContextProjection | None:
        projection_id = self._active.get(thread_id)
        if projection_id is None:
            return None
        return await self.get_projection(projection_id)

    async def activate(self, thread_id: str, projection_id: UUID) -> None:
        target = await self.get_projection(projection_id)
        if target is None:
            raise ValueError(f"cannot activate unpersisted projection {projection_id}")
        current = await self.get_active(thread_id)
        if current is not None and (
            target.covered_count < current.covered_count
            or target.to_seq < current.to_seq
        ):
            return
        self._active[thread_id] = projection_id

    async def restore_previous_active(
        self,
        thread_id: str,
        projection_id: UUID,
        previous: ContextProjection | None,
    ) -> None:
        if self._active.get(thread_id) != projection_id:
            return
        if previous is None:
            self._active.pop(thread_id, None)
        else:
            self._active[thread_id] = previous.projection_id

    async def list_projections(self, thread_id: str) -> list[ContextProjection]:
        return [
            row[0]
            for row in sorted(
                self._rows.values(),
                key=lambda item: self._order[item[0].projection_id],
            )
            if row[0].thread_id == thread_id
        ]

    async def slots_for(self, projection_id: UUID) -> tuple[ProjectionSlot, ...]:
        row = self._rows.get(projection_id)
        return row[1] if row is not None else ()

    async def load_circuit(self, thread_id: str) -> CompactionCircuit | None:
        return self._circuits.get(thread_id)

    async def save_circuit(self, circuit: CompactionCircuit) -> None:
        self._circuits[circuit.thread_id] = circuit


class RecorderArchiveSequenceLookup(ArchiveSequenceLookup):
    """Sequence lookup over an archive adapter exposing list_records (no SQL)."""

    def __init__(self, records: ArchiveRecordLister) -> None:
        self._records = records

    async def sequences_for(
        self,
        session_id: UUID,
        record_ids: Sequence[UUID],
        *,
        actor_kind: str,
        actor_id: str,
    ) -> dict[UUID, int]:
        wanted = set(record_ids)
        if not wanted:
            return {}
        all_records = await self._records.list_records(session_id)
        return {
            record.id: record.sequence
            for record in all_records
            if record.id in wanted
            and record.actor.kind == actor_kind
            and record.actor.id == actor_id
            and record.kind != "model.request"
        }


class TrajectoryContentReader(CanonicalContentReader):
    """Canonical content reader backed by an ArchiveRecordLister seam."""

    def __init__(self, lister: ArchiveRecordLister) -> None:
        self._lister = lister
        self._filter = CanonicalRecordFilter()

    async def content_records(
        self,
        session_id: UUID,
        *,
        actor_kind: str,
        actor_id: str,
        record_ids: Sequence[UUID],
        tool_call_ids: Sequence[str],
        to_seq: int,
    ) -> list[ArchiveRecord]:
        return self._filter.select_content(
            await self._lister.list_records(session_id),
            actor_kind=actor_kind,
            actor_id=actor_id,
            record_ids=record_ids,
            tool_call_ids=tool_call_ids,
            to_seq=to_seq,
        )
