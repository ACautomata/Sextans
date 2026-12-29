from __future__ import annotations

import time
from uuid import UUID

from sextans.contracts.memory import (
    ArchiveReadInput,
    ArchiveReadOutput,
    ArchiveSearchInput,
    ArchiveSearchOutput,
    ArchiveSqlQueryInput,
    ArchiveSqlQueryOutput,
    ArchiveWindowInput,
    ArchiveWindowOutput,
)

from memory.application.archive.model import (
    ArchiveResultProjector,
    ArchiveScopePolicy,
)
from memory.application.archive.repository import (
    ArchiveMetricsRecorder,
    CanonicalArchiveRepository,
    CanonicalArchiveSqlQuery,
)
from memory.application.hotnote.model import ActorIdentity, HotNoteNotFound, TaskAccess
from memory.application.hotnote.repository import TaskAccessRepository
from memory.application.index.model import MemoryIndexNotFound


class SessionArchiveRetrieval:
    """Coordinates task authorization, scope policy and bounded archive reads."""

    def __init__(
        self,
        repository: CanonicalArchiveRepository,
        access: TaskAccessRepository,
        policy: ArchiveScopePolicy,
        projector: ArchiveResultProjector,
        metrics: ArchiveMetricsRecorder | None = None,
        search_mode: str = "bigram",
    ) -> None:
        self._repository = repository
        self._access = access
        self._policy = policy
        self._projector = projector
        self._metrics = metrics
        self._search_mode = search_mode

    async def search(
        self, identity: ActorIdentity, request: ArchiveSearchInput
    ) -> ArchiveSearchOutput:
        started = time.monotonic()
        try:
            task = await self._load_task(identity, request.session_id)
            self._policy.authorize_request(
                identity, task, request.session_id, "memory_archive_search"
            )
            scope = self._policy.record_filter(identity)
            rows = await self._repository.search(
                scope,
                tenant_id=task.tenant_id,
                session_id=request.session_id,
                owner_id=task.owner_id,
                query=request.query,
                row_limit=request.row_limit,
            )
            result = self._projector.search(rows, request)
        except Exception:
            self._record("search", self._search_mode, "error", started)
            raise
        self._record(
            "search",
            self._search_mode,
            "success",
            started,
            result.row_count,
            result.bytes_returned,
        )
        return result

    async def read(
        self, identity: ActorIdentity, request: ArchiveReadInput
    ) -> ArchiveReadOutput:
        started = time.monotonic()
        try:
            task = await self._load_task(identity, request.session_id)
            self._policy.authorize_request(
                identity, task, request.session_id, "memory_archive_read"
            )
            record = await self._repository.read(
                tenant_id=task.tenant_id, record_id=request.record_id
            )
            if record is None:
                raise MemoryIndexNotFound(str(request.record_id))
            self._policy.authorize_record(identity, task, record)
            self._policy.verify_integrity(record)
            result = self._projector.read(record, request)
        except Exception:
            self._record("read", "btree", "error", started)
            raise
        self._record(
            "read",
            "btree",
            "success",
            started,
            result.row_count,
            result.bytes_returned,
        )
        return result

    async def window(
        self, identity: ActorIdentity, request: ArchiveWindowInput
    ) -> ArchiveWindowOutput:
        started = time.monotonic()
        try:
            task = await self._load_task(identity, request.session_id)
            self._policy.authorize_request(
                identity, task, request.session_id, "memory_archive_window"
            )
            scope = self._policy.record_filter(identity)
            rows = await self._repository.window(
                scope,
                tenant_id=task.tenant_id,
                session_id=request.session_id,
                owner_id=task.owner_id,
                start_sequence=request.start_sequence,
                end_sequence=request.end_sequence,
                row_limit=request.row_limit,
            )
            result = self._projector.window(rows, request)
        except Exception:
            self._record("window", "btree", "error", started)
            raise
        self._record(
            "window",
            "btree",
            "success",
            started,
            result.row_count,
            result.bytes_returned,
        )
        return result

    def _record(
        self,
        operation: str,
        mode: str,
        outcome: str,
        started: float,
        row_count: int = 0,
        bytes_returned: int = 0,
    ) -> None:
        if self._metrics is not None:
            self._metrics.record_retrieval(
                operation=operation,
                mode=mode,
                outcome=outcome,
                duration_seconds=max(0.0, time.monotonic() - started),
                row_count=row_count,
                bytes_returned=bytes_returned,
            )

    async def _load_task(
        self, identity: ActorIdentity, session_id: UUID
    ) -> TaskAccess:
        task = await self._access.authorize(identity, session_id, write=False)
        if task is None:
            raise HotNoteNotFound(str(session_id))
        return task


class QueryCanonicalArchive:
    """Authorizes and runs bounded read-only SQL over the scoped canonical view."""

    def __init__(
        self,
        query: CanonicalArchiveSqlQuery,
        access: TaskAccessRepository,
        policy: ArchiveScopePolicy,
        metrics: ArchiveMetricsRecorder | None = None,
    ) -> None:
        self._query = query
        self._access = access
        self._policy = policy
        self._metrics = metrics

    async def execute(
        self, identity: ActorIdentity, request: ArchiveSqlQueryInput
    ) -> ArchiveSqlQueryOutput:
        started = time.monotonic()
        try:
            task = await self._access.authorize(identity, request.session_id, write=False)
            if task is None:
                raise HotNoteNotFound(str(request.session_id))
            self._policy.authorize_request(
                identity, task, request.session_id, "memory_archive_query"
            )
            self._policy.record_filter(identity)
            result = await self._query.execute(
                identity,
                request.session_id,
                request.sql,
                owner_id=task.owner_id,
                row_limit=request.row_limit,
                byte_limit=request.byte_limit,
                timeout_ms=request.timeout_ms,
            )
        except Exception:
            self._record("error", started)
            raise
        self._record("success", started, result.row_count, result.bytes_returned)
        return result

    def _record(
        self,
        outcome: str,
        started: float,
        row_count: int = 0,
        bytes_returned: int = 0,
    ) -> None:
        if self._metrics is not None:
            self._metrics.record_retrieval(
                operation="query",
                mode="sql",
                outcome=outcome,
                duration_seconds=max(0.0, time.monotonic() - started),
                row_count=row_count,
                bytes_returned=bytes_returned,
            )
