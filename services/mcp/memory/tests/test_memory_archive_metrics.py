"""#191 memory archive retrieval latency/row/bytes metrics (TDD)."""

from __future__ import annotations

import os
from hashlib import sha256
from uuid import UUID, uuid4

import pytest

os.environ.setdefault("INTERNAL_JWT_SECRET", "test-memory-metrics-secret")
os.environ.setdefault("ALLOW_DEV_DEFAULTS", "true")

from memory.application.archive.model import (
    ArchiveRecordCandidate,
    ArchiveResultProjector,
    ArchiveScopePolicy,
)
from memory.application.archive.repository import ArchiveMetricsRecorder
from memory.application.archive.use_case import (
    QueryCanonicalArchive,
    SessionArchiveRetrieval,
)
from memory.application.hotnote.model import ActorIdentity, TaskAccess
from memory.application.index.access import MemoryAuthorization
from memory.application.index.model import MemoryIndexNotFound
from memory.config import ArchiveSearchMode
from memory.metrics import ArchiveRetrievalMetrics
from sextans.common import ServiceMetrics
from sextans.common.search import CjkBigramTokenizer
from sextans.contracts.memory import (
    ArchiveReadInput,
    ArchiveSearchInput,
    ArchiveSqlQueryInput,
    ArchiveSqlQueryOutput,
    ArchiveWindowInput,
)


class MetricsTaskAccess:
    def __init__(self, task: TaskAccess) -> None:
        self._task = task

    async def authorize(self, identity, session_id, *, write):
        if session_id != self._task.session_id:
            return None
        return self._task


class MetricsArchiveRepository:
    def __init__(self, tenant_id: UUID, session_id: UUID, owner_id: UUID) -> None:
        content = "检测记录：批次 LOT-992 实测含水率为 13.7%。"
        self.row = ArchiveRecordCandidate(
            record_id=uuid4(),
            tenant_id=tenant_id,
            user_id=owner_id,
            session_id=session_id,
            sequence=7,
            kind="tool.result",
            actor_kind="main_assistant",
            actor_id="main",
            role="member",
            content=content,
            sha256=sha256(content.encode("utf-8")).hexdigest(),
        )

    async def search(
        self, scope, *, tenant_id, session_id, owner_id, query, row_limit
    ) -> list[ArchiveRecordCandidate]:
        return [self.row]

    async def read(self, *, tenant_id, record_id) -> ArchiveRecordCandidate | None:
        if record_id == self.row.record_id:
            return self.row
        return None

    async def window(
        self,
        scope,
        *,
        tenant_id,
        session_id,
        owner_id,
        start_sequence,
        end_sequence,
        row_limit,
    ) -> list[ArchiveRecordCandidate]:
        return [self.row]


class MetricsSqlQuery:
    async def execute(
        self,
        identity,
        session_id,
        sql,
        *,
        owner_id,
        row_limit,
        byte_limit,
        timeout_ms,
    ) -> ArchiveSqlQueryOutput:
        return ArchiveSqlQueryOutput(
            session_id=session_id,
            columns=["sequence"],
            rows=[{"sequence": 7}],
            row_count=1,
            bytes_returned=64,
            truncated=False,
        )


class ArchiveMetricsFixture:
    def __init__(self, mode: ArchiveSearchMode) -> None:
        self.tenant_id = uuid4()
        self.owner_id = uuid4()
        self.session_id = uuid4()
        task = TaskAccess(
            tenant_id=self.tenant_id,
            session_id=self.session_id,
            owner_id=self.owner_id,
            can_read=True,
            can_write=True,
            writable=True,
        )
        access = MetricsTaskAccess(task)
        self.metrics = ServiceMetrics(service="memory")
        recorder: ArchiveMetricsRecorder = ArchiveRetrievalMetrics(
            self.metrics.registry, mode
        )
        self.repository = MetricsArchiveRepository(
            self.tenant_id, self.session_id, self.owner_id
        )
        self.retrieval = SessionArchiveRetrieval(
            self.repository,
            access,
            ArchiveScopePolicy(MemoryAuthorization()),
            ArchiveResultProjector(CjkBigramTokenizer()),
            metrics=recorder,
            search_mode=mode,
        )
        self.sql_query = QueryCanonicalArchive(
            MetricsSqlQuery(),
            access,
            ArchiveScopePolicy(MemoryAuthorization()),
            metrics=recorder,
        )
        self.actor = ActorIdentity(
            tenant_id=self.tenant_id,
            user_id=self.owner_id,
            session_id=self.session_id,
            role="member",
            actor_kind="main_assistant",
            actor_id="main",
        )


class TestArchiveRetrievalMetrics:
    async def test_search_read_window_and_sql_record_latency_rows_and_bytes(self) -> None:
        fx = ArchiveMetricsFixture("bigram")
        await fx.retrieval.search(
            fx.actor, ArchiveSearchInput(session_id=fx.session_id, query="含水率")
        )
        await fx.retrieval.read(
            fx.actor,
            ArchiveReadInput(
                session_id=fx.session_id, record_id=fx.repository.row.record_id
            ),
        )
        await fx.retrieval.window(
            fx.actor, ArchiveWindowInput(session_id=fx.session_id, start_sequence=1)
        )
        with pytest.raises(MemoryIndexNotFound):
            await fx.retrieval.read(
                fx.actor,
                ArchiveReadInput(session_id=fx.session_id, record_id=uuid4()),
            )
        await fx.sql_query.execute(
            fx.actor,
            ArchiveSqlQueryInput(
                session_id=fx.session_id,
                sql="SELECT sequence FROM canonical_archive",
            ),
        )

        body = fx.metrics.render()
        assert "sextans_archive_retrieval_duration_seconds_count" in body
        assert "sextans_archive_retrieval_rows_count" in body
        assert "sextans_archive_retrieval_bytes_sum" in body
        assert 'operation="search"' in body and 'mode="bigram"' in body
        assert 'operation="read"' in body and 'mode="btree"' in body
        assert 'operation="window"' in body
        assert 'operation="query"' in body and 'mode="sql"' in body
        assert 'outcome="error"' in body
        for line in body.splitlines():
            if line.startswith("sextans_archive_retrieval"):
                assert 'session_id="' not in line
                assert 'record_id="' not in line

    async def test_trigram_mode_label_propagates_to_search_metrics(self) -> None:
        fx = ArchiveMetricsFixture("pg_trgm")
        await fx.retrieval.search(
            fx.actor, ArchiveSearchInput(session_id=fx.session_id, query="含水率")
        )
        body = fx.metrics.render()
        search_line = next(
            line
            for line in body.splitlines()
            if line.startswith("sextans_archive_retrieval_total{")
            and 'operation="search"' in line
        )
        assert 'mode="pg_trgm"' in search_line
