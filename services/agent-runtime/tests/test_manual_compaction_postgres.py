from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from adapter.storage.archive import InMemoryRawObjectStore
from langchain_core.messages import HumanMessage
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.postgres import PostgresArchiveRecorder
from runtime.app.compaction.manual import ManualCompactionService
from runtime.app.compaction.model import (
    CompactionConfig,
    CompactionSessionNotFound,
)
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import (
    InMemoryProjectionRepository,
    RecorderArchiveSequenceLookup,
    TrajectoryContentReader,
)
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.projection_store import (
    PostgresArchiveContentReader,
    PostgresArchiveSequenceLookup,
    PostgresProjectionRepository,
    PostgresSessionExistenceLookup,
)
from sextans.contracts import ManualCompactRequest


class PgManualObjectStore:
    def __init__(self) -> None:
        self.inner = InMemoryRawObjectStore()

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        self.inner.put(key, data, content_type)

    async def get(self, key: str) -> bytes:
        return self.inner.get(key)

    async def promote(self, staging_key: str, final_key: str) -> None:
        self.inner.promote(staging_key, final_key)

    async def discard_staging(self, key: str) -> bool:
        self.inner.discard_staging(key)
        return True

    async def list_keys(self, prefix: str) -> list[str]:
        return self.inner.list_keys(prefix)


class PgManualFixtures:
    @staticmethod
    def make_dsn(schema: str) -> str:
        settings = Settings.from_env()
        base = settings.database_url.replace("/sextans", "/" + os.environ["POSTGRES_TEST_DB"])
        return settings.__class__(
            database_url=base,
            redis_url=settings.redis_url,
            internal_jwt_secret=settings.internal_jwt_secret,
            llm=settings.llm,
        ).conninfo(schema)

    async def open_pool(
        self, schema: str, *, dict_rows: bool = False
    ) -> AsyncConnectionPool:
        kwargs: dict[str, Any] = {"autocommit": True, "prepare_threshold": 0}
        if dict_rows:
            kwargs["row_factory"] = dict_row
        pool = AsyncConnectionPool(
            self.make_dsn(schema), open=False, kwargs=kwargs
        )
        await pool.open()
        return pool

    @staticmethod
    def history(count: int = 12) -> list[HumanMessage]:
        return [
            HumanMessage(
                content=(
                    f"硬性约束第{index}条：温度不得超过 {40 + index} 度。"
                    f"批次 B-{index} 实测读数为 {index}.5 MPa。" * 8
                ),
                id=f"pg-manual-{index}",
            )
            for index in range(count)
        ]


_pg_manual_fixtures = PgManualFixtures()
make_pg_history = _pg_manual_fixtures.history


class NullPromptSource:
    def schemas_for(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        return []

    def system_block(
        self, state: dict[str, Any], hot_note_section: str | None = None
    ) -> str:
        return "系统提示"

    async def hot_note_section(self, state: dict[str, Any]) -> str | None:
        return None


class RecordingCheckpointReader:
    def __init__(self, values: dict[str, Any]) -> None:
        self.values = values
        self.calls: list[tuple[UUID, str | None]] = []

    async def checkpoint_for(
        self, session_id: UUID, execution_id: str | None = None
    ) -> SimpleNamespace:
        self.calls.append((session_id, execution_id))
        return SimpleNamespace(values=dict(self.values))


class TestManualCompactionPostgres:
    async def test_pg_manual_row_and_archive_marked_manual_with_focus_and_deduped(
        self,
    ) -> None:
        fixtures = PgManualFixtures()
        session_pool = await fixtures.open_pool("session", dict_rows=True)
        archive_pool = await fixtures.open_pool("session")
        repo = PostgresProjectionRepository(session_pool)
        await repo.setup()
        session_id = uuid4()
        thread_id = str(session_id)
        objects = PgManualObjectStore()
        recorder = PostgresArchiveRecorder(archive_pool, objects)
        budget = ContextBudget(max_tokens=4000, tool_output_max_chars=12000)
        trajectory = ArchiveCapture(recorder, max_retries=0)
        compactor = ContextCompactor(
            config=CompactionConfig(
                trigger_fraction=0.70, tail_fraction=0.20, failure_threshold=3
            ),
            repository=repo,
            sequence_lookup=PostgresArchiveSequenceLookup(archive_pool),
            trajectory=trajectory,
            context_budget=budget,
             algorithm_registry=AlgorithmRegistry.default(budget),
            content_reader=PostgresArchiveContentReader(archive_pool, objects),
        )
        state: dict[str, Any] = {
            "messages": make_pg_history(12),
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-pg-manual",
            "request_id": "req-pg-manual",
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        try:
            view = await compactor.view_for(
                state, "系统提示", [], thread_id=thread_id,
                trigger_source="manual", focus="PG-FOCUS-甲",
            )
            assert view is not None and view.compacted_now is True

            fresh_repo = PostgresProjectionRepository(session_pool)
            active = await fresh_repo.get_active(thread_id)
            assert active is not None
            assert active.projection_id == view.projection.projection_id
            assert active.trigger_source == "manual"
            assert active.audit_metadata["focus"] == "PG-FOCUS-甲"
            slots = await fresh_repo.slots_for(active.projection_id)
            assert slots and all(
                slot.slot_key != "focus" for slot in slots
            )
            assert "PG-FOCUS-甲" not in active.content_text

            rows_before = await fresh_repo.list_projections(thread_id)
            second = await compactor.view_for(
                dict(state), "系统提示", [], thread_id=thread_id,
                trigger_source="manual", focus="PG-FOCUS-甲",
            )
            assert second is not None and second.compacted_now is False
            assert second.projection.projection_id == active.projection_id
            rows_after = await fresh_repo.list_projections(thread_id)
            assert len(rows_after) == len(rows_before)
            still_active = await fresh_repo.get_active(thread_id)
            assert still_active is not None and still_active.to_seq == active.to_seq

            compacted_records = [
                r
                for r in await recorder.list_records(session_id)
                if r.kind == "context.compacted"
            ]
            assert len(compacted_records) == 1
            assert compacted_records[0].payload["trigger_source"] == "manual"
            assert compacted_records[0].payload["focus"] == "PG-FOCUS-甲"
        finally:
            async with session_pool.connection() as conn:
                await conn.execute(
                    "DELETE FROM runtime_checkpoint.context_projection_active "
                    "WHERE thread_id = %s",
                    (thread_id,),
                )
                await conn.execute(
                    "DELETE FROM runtime_checkpoint.context_compaction_circuit "
                    "WHERE thread_id = %s",
                    (thread_id,),
                )
                await conn.execute(
                    "DELETE FROM runtime_checkpoint.context_projection_slot "
                    "WHERE projection_id IN (SELECT projection_id FROM "
                    "runtime_checkpoint.context_projection WHERE thread_id = %s)",
                    (thread_id,),
                )
                await conn.execute(
                    "DELETE FROM runtime_checkpoint.context_projection WHERE thread_id = %s",
                    (thread_id,),
                )
            async with archive_pool.connection() as conn:
                await conn.execute(
                    "SELECT 1 FROM raw_archive_record WHERE session_id = %s",
                    (session_id,),
                )
            await archive_pool.close()
            await session_pool.close()

    async def test_pg_session_existence_lookup_gates_manual_service_before_checkpoint(
        self,
    ) -> None:
        fixtures = PgManualFixtures()
        session_pool = await fixtures.open_pool("session", dict_rows=True)
        archive_pool = await fixtures.open_pool("session")
        session_id = uuid4()
        tenant_id = uuid4()
        state = {
            "messages": make_pg_history(6),
            "session_id": str(session_id),
            "tenant_id": str(tenant_id),
            "user_id": str(uuid4()),
            "run_id": "run-pg-session-lookup",
            "request_id": "req-pg-session-lookup",
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        reader = RecordingCheckpointReader(state)
        budget = ContextBudget(max_tokens=6000, tool_output_max_chars=12000)
        compactor, _, _ = self._in_memory_compactor(budget)
        prompts = NullPromptSource()

        try:
            async with session_pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO session (id, tenant_id, user_id, kind, stage, "
                    "title, status, review_mode, run_state, waiting_for, depth, "
                    "created_at, updated_at) VALUES "
                    "(%s, %s, %s, 'research_task', NULL, 'pg-manual', 'active', "
                    "'auto', 'idle', '[]'::jsonb, 0, now(), now())",
                    (session_id, tenant_id, uuid4()),
                )
            lookup = PostgresSessionExistenceLookup(archive_pool)
            service = ManualCompactionService(
                compactor=compactor,
                checkpoints=reader,
                prompts=prompts,
                sessions=lookup,
            )

            missing_request = ManualCompactRequest(
                session_id=uuid4(),
                tenant_id=tenant_id,
                user_id=uuid4(),
                request_id="req-missing-session",
            )
            with pytest.raises(CompactionSessionNotFound):
                await service.execute(missing_request)
            wrong_tenant_request = ManualCompactRequest(
                session_id=session_id,
                tenant_id=uuid4(),
                user_id=uuid4(),
                request_id="req-wrong-tenant",
            )
            with pytest.raises(CompactionSessionNotFound):
                await service.execute(wrong_tenant_request)
            assert reader.calls == []

            valid_request = ManualCompactRequest(
                session_id=session_id,
                tenant_id=tenant_id,
                user_id=uuid4(),
                request_id="req-existing-session",
            )
            response = await service.execute(valid_request)
            assert response.compacted is True or response.projection_id is not None
            assert len(reader.calls) == 1
        finally:
            async with session_pool.connection() as conn:
                await conn.execute(
                    "DELETE FROM session WHERE id = %s", (session_id,)
                )
            await archive_pool.close()
            await session_pool.close()

    @staticmethod
    def _in_memory_compactor(budget: ContextBudget) -> tuple[Any, Any, Any]:
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        instance = ContextCompactor(
            config=CompactionConfig(
                trigger_fraction=0.70, tail_fraction=0.20, failure_threshold=3
            ),
            repository=repo,
            sequence_lookup=RecorderArchiveSequenceLookup(archive),
            trajectory=ArchiveCapture(archive, max_retries=0),
            context_budget=budget,
            content_reader=TrajectoryContentReader(
                ArchiveCapture(archive, max_retries=0)
            ),
            algorithm_registry=AlgorithmRegistry.default(budget),
        )
        return instance, archive, repo
