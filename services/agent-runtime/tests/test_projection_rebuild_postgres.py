from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
from adapter.storage.archive import InMemoryRawObjectStore
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row, tuple_row
from psycopg_pool import AsyncConnectionPool
from pydantic import Field
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.postgres import PostgresArchiveRecorder
from runtime.app.compaction.model import (
    BackfillRequest,
    CompactionConfig,
    RebuildRequest,
    UnknownAlgorithmVersionError,
)
from runtime.app.compaction.projection import ProjectionBuilder
from runtime.app.compaction.rebuild import ProjectionRebuilder
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import InMemoryProjectionRepository, TrajectoryContentReader
from runtime.app.compaction.timeline import CanonicalTimeline
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.compaction.validation import ProjectionValidator
from runtime.app.config import Settings
from runtime.app.context import ContextBudget, ToolResultRetention
from runtime.app.events import NullEventWriter
from runtime.app.graph import ReActGraph
from runtime.app.projection_store import (
    PostgresArchiveContentReader,
    PostgresArchiveSequenceLookup,
    PostgresProjectionRepository,
)
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from sextans.contracts import RuntimeMessage, RuntimeRunRequest


class PgRebuildObjectStore:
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


class PgRebuildScriptModel(BaseChatModel):
    seen: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "pg-rebuild-script-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(
        self, messages, stop=None, run_manager=None, **kwargs
    ) -> ChatResult:
        self.seen.append(list(messages))
        index = len(self.seen)
        body = f"第{index}轮分析结论：导热系数实测 0.812 W/mK，固化温度控制在 60 度。" * 30
        msg = AIMessage(content=body, id=f"pg-rebuild-ai-{index}")
        return ChatResult(generations=[ChatGeneration(message=msg)])


class PgRebuildFixtures:
    @staticmethod
    def make_dsn(schema: str) -> str:
        settings = Settings.from_env()
        base = settings.database_url.replace(
            "/sextans", "/" + os.environ["POSTGRES_TEST_DB"]
        )
        return settings.__class__(
            database_url=base,
            redis_url=settings.redis_url,
            internal_jwt_secret=settings.internal_jwt_secret,
            llm=settings.llm,
        ).conninfo(schema)

    @pytest.fixture
    async def pg_env(self) -> AsyncIterator[PgRebuildEnvironment]:
        env = PgRebuildEnvironment(self)
        await env.start()
        try:
            yield env
        finally:
            await env.close()

    async def open_pool(
        self, schema: str, *, dict_rows: bool = True
    ) -> AsyncConnectionPool:
        pool = AsyncConnectionPool(
            self.make_dsn(schema),
            open=False,
            kwargs={
                "autocommit": True,
                "row_factory": dict_row if dict_rows else tuple_row,
                "prepare_threshold": 0,
            },
        )
        await pool.open()
        return pool


class PgRebuildEnvironment:
    def __init__(self, pg_fixtures: PgRebuildFixtures) -> None:
        self._pg_fixtures = pg_fixtures
        self.cp_pool: AsyncConnectionPool | None = None
        self.archive_pool: AsyncConnectionPool | None = None

    async def start(self) -> None:
        bootstrap = await self._pg_fixtures.open_pool("public")
        async with bootstrap.connection() as conn:
            await conn.execute("CREATE SCHEMA IF NOT EXISTS runtime_checkpoint")
        await bootstrap.close()
        self.cp_pool = await self._pg_fixtures.open_pool("runtime_checkpoint")
        self.archive_pool = await self._pg_fixtures.open_pool(
            "session", dict_rows=False
        )

    async def close(self) -> None:
        if self.cp_pool is not None:
            await self.cp_pool.close()
        if self.archive_pool is not None:
            await self.archive_pool.close()

    async def clean_thread(self, thread_id: str) -> None:
        if self.cp_pool is None:
            return
        async with self.cp_pool.connection() as conn:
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
                "DELETE FROM runtime_checkpoint.context_projection "
                "WHERE thread_id = %s",
                (thread_id,),
            )


_pg_fixtures = PgRebuildFixtures()
pg_env = _pg_fixtures.pg_env


class TestPostgresProjectionRebuild:
    async def test_pg_rebuild_and_backfill_are_idempotent_versioned_and_safe(
        self, pg_env: PgRebuildEnvironment
    ) -> None:
        assert pg_env.cp_pool is not None
        assert pg_env.archive_pool is not None
        cp_pool = pg_env.cp_pool
        archive_pool = pg_env.archive_pool
        repo = PostgresProjectionRepository(cp_pool)
        await repo.setup()
        await repo.setup()

        checkpointer = AsyncPostgresSaver(cp_pool)
        await checkpointer.setup()
        objects = PgRebuildObjectStore()
        recorder = PostgresArchiveRecorder(archive_pool, objects)
        sequence_lookup = PostgresArchiveSequenceLookup(archive_pool)
        content_reader = PostgresArchiveContentReader(archive_pool, objects)
        budget = ContextBudget(max_tokens=3200, tool_output_max_chars=12000)
        memory_repo = InMemoryProjectionRepository()
        graph = ReActGraph(
            PgRebuildScriptModel(),
            checkpointer=checkpointer,
            catalog=ToolCatalog([]),
            context_budget=budget,
            tool_result_retention=ToolResultRetention(
                max_result_chars=12000, max_session_chars=40000
            ),
            archive=recorder,
            compaction_config=CompactionConfig(
                trigger_fraction=0.60, tail_fraction=0.20
            ),
            projection_repository=memory_repo,
            archive_sequence_lookup=sequence_lookup,
            archive_content_reader=content_reader,
        ).compile()
        orchestrator = RunOrchestrator(
            graph, NullEventWriter(), archive=recorder
        )
        session_id = uuid4()
        thread_id = str(session_id)
        prompts = [
            "研发目标：固化动力学评估。约束：固化温度不得超过 85 度，只允许用 A 树脂。",
            "补充约束：升温速率不得超过 5 度/分钟，请评估批次 12 的数据并说明偏差来源。",
            "继续分析批次 13 的固化曲线并给出结论与后续验证计划。",
            "水位之后的追加问题：请汇总当前仍有效的温度约束并确认是否变化。",
        ]
        for turn, text in enumerate(prompts):
            request = RuntimeRunRequest(
                session_id=session_id,
                tenant_id=uuid4(),
                user_id=uuid4(),
                session_kind="research_task",
                message=RuntimeMessage(
                    id=uuid4(),
                    seq=turn + 1,
                    content=[{"type": "text", "text": text}],
                ),
                request_id=f"req-pg-rebuild-{turn}",
                role="member",
            )
            await orchestrator.run(request, f"run-pg-rebuild-{turn}")

        realtime_active = await memory_repo.get_active(thread_id)
        assert realtime_active is not None
        assert realtime_active.algorithm_version == "context-projection-v2"
        assert (
            await repo.get_projection(realtime_active.projection_id)
        ) is None

        all_records_before = await recorder.list_records(session_id)
        compacted_records = [
            r for r in all_records_before if r.kind == "context.compacted"
        ]
        assert compacted_records
        first_watermark = int(compacted_records[0].payload["to_seq"])
        post_watermark_before = [
            r for r in all_records_before if r.sequence > first_watermark
        ]
        assert post_watermark_before

        registry = AlgorithmRegistry(
            (
                ProjectionBuilder(
                    budget, algorithm_version="context-projection-v2"
                ),
                ProjectionBuilder(
                    budget, algorithm_version="context-projection-v3"
                ),
            ),
            default_version="context-projection-v2",
        )
        rebuilder = ProjectionRebuilder(
            repository=repo,
            archive=recorder,
            registry=registry,
        )
        req_v2 = RebuildRequest(
            session_id=session_id,
            thread_id=thread_id,
            from_seq=realtime_active.from_seq,
            to_seq=realtime_active.to_seq,
            algorithm_version="context-projection-v2",
        )
        rebuilt1 = await rebuilder.rebuild(req_v2)
        rebuilt2 = await rebuilder.rebuild(req_v2)
        assert rebuilt1.inserted is True
        assert rebuilt2.inserted is False
        assert rebuilt1.activated is False
        assert rebuilt1.projection.content_hash == realtime_active.content_hash
        assert rebuilt1.projection.projection_id == realtime_active.projection_id
        assert rebuilt1.projection.content_text == realtime_active.content_text
        assert await repo.get_active(thread_id) is None

        slots = await repo.slots_for(rebuilt1.projection.projection_id)
        assert slots
        expected_slots = (
            await memory_repo.slots_for(realtime_active.projection_id)
        )
        assert slots == expected_slots

        async with cp_pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT algorithm_version, content_hash, content_text "
                "FROM runtime_checkpoint.context_projection "
                "WHERE projection_id = %s",
                (rebuilt1.projection.projection_id,),
            )
            row = await cursor.fetchone()
        assert row is not None
        assert row["algorithm_version"] == "context-projection-v2"
        assert row["content_hash"] == realtime_active.content_hash

        # Backfill under bumped version twice into Postgres: idempotent, v2 untouched.
        backfill_req = BackfillRequest(
            session_id=session_id,
            thread_id=thread_id,
            algorithm_version="context-projection-v3",
        )
        bf1 = await rebuilder.backfill(backfill_req)
        bf2 = await rebuilder.backfill(backfill_req)
        assert len(bf1.results) == len(compacted_records)
        assert len(bf2.results) == len(bf1.results)
        assert all(r.inserted for r in bf1.results)
        assert all(not r.inserted for r in bf2.results)
        assert all(
            r.projection.algorithm_version == "context-projection-v3"
            and r.projection.to_seq <= max(int(c.payload["to_seq"]) for c in compacted_records)
            for r in bf1.results
        )
        assert all(
            r1.projection.projection_id == r2.projection.projection_id
            for r1, r2 in zip(bf1.results, bf2.results, strict=True)
        )
        assert await repo.get_active(thread_id) is None

        # Repeatable migration after data exists does not wipe or alter rows.
        await repo.setup()
        old_still = await repo.get_projection(rebuilt1.projection.projection_id)
        assert old_still is not None
        assert old_still.content_text == realtime_active.content_text
        assert old_still.algorithm_version == "context-projection-v2"

        reader_repo = PostgresProjectionRepository(cp_pool)
        all_records_after = await recorder.list_records(session_id)
        assert [r.id for r in all_records_after] == [
            r.id for r in all_records_before
        ]
        assert [r.sequence for r in all_records_after] == [
            r.sequence for r in all_records_before
        ]

        versions = {
            p.algorithm_version
            for p in await reader_repo.list_projections(thread_id)
        }
        assert versions == {"context-projection-v2", "context-projection-v3"}
        assert await reader_repo.get_active(thread_id) is None
        await pg_env.clean_thread(thread_id)

    async def test_pg_rebuilt_candidate_passes_validator_and_old_view_recovers(
        self, pg_env: PgRebuildEnvironment
    ) -> None:
        assert pg_env.cp_pool is not None
        assert pg_env.archive_pool is not None
        cp_pool = pg_env.cp_pool
        archive_pool = pg_env.archive_pool
        repo = PostgresProjectionRepository(cp_pool)
        await repo.setup()

        objects = PgRebuildObjectStore()
        recorder = PostgresArchiveRecorder(archive_pool, objects)
        sequence_lookup = PostgresArchiveSequenceLookup(archive_pool)
        budget = ContextBudget(max_tokens=2000, tool_output_max_chars=12000)
        compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.55, tail_fraction=0.20),
            repository=InMemoryProjectionRepository(),
            sequence_lookup=sequence_lookup,
            trajectory=ArchiveCapture(recorder),
            context_budget=budget,
            content_reader=TrajectoryContentReader(
                ArchiveCapture(recorder)
            ),
            algorithm_registry=AlgorithmRegistry.default(budget),
        )
        session_id = uuid4()
        thread_id = f"pg-val-{session_id}"
        capture = ArchiveCapture(recorder)
        compactor._trajectory = capture
        messages: list[AnyMessage] = [
            HumanMessage(
                content="研发目标：复合材料固化评估。必须满足拉伸速率不超过 50 mm/min。",
                id="pgv-u1",
            ),
            AIMessage(content="确认采用方法 A，已确认拉伸速率上限 50 mm/min。", id="pgv-a1"),
            ToolMessage(
                content=(
                    "固化曲线实测数据：峰值温度 62 度，固化度 96.4%，残单 0.08%。" * 25
                ),
                tool_call_id="pgv-tc1",
                id="pgv-t1",
            ),
            HumanMessage(content="补充约束：环境湿度不得超过 60%。" + "说明" * 200, id="pgv-u2"),
            AIMessage(content="收到，湿度上限 60%。", id="pgv-a2"),
            HumanMessage(content="后续问题：当前有效约束有哪些？" + "背景" * 300, id="pgv-u3"),
        ]
        state: dict[str, Any] = {
            "messages": messages,
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-pgv",
            "request_id": "req-pgv",
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        view = await compactor.view_for(state, "系统提示：材料研发。", [], thread_id=thread_id)
        assert view is not None and view.compacted_now is True
        realtime = view.projection

        rebuilder = ProjectionRebuilder(
            repository=repo,
            archive=recorder,
            registry=AlgorithmRegistry.default(budget),
        )
        result = await rebuilder.rebuild(
            RebuildRequest(
                session_id=session_id,
                thread_id=thread_id,
                from_seq=realtime.from_seq,
                to_seq=realtime.to_seq,
            )
        )
        assert result.inserted is True
        assert result.activated is False
        persisted = result.projection
        slots = await repo.slots_for(persisted.projection_id)

        records = await recorder.list_records(session_id)
        timeline_messages = [
            entry.message
            for entry in CanonicalTimeline(records).for_actor(
                session_id, "main_assistant", "main"
            )
        ]
        validator = ProjectionValidator(
            budget,
            sequence_lookup,
            AlgorithmRegistry(
                (
                    ProjectionBuilder(budget),
                    ProjectionBuilder(budget, algorithm_version="context-projection-v3"),
                ),
                default_version="context-projection-v2",
            ),
        )
        validation = await validator.validate(
            persisted,
            slots,
            candidate=persisted,
            messages=timeline_messages,
            tail_messages=[
                m for m in timeline_messages if m.id == persisted.tail_start_message_id
            ],
            system_prompt="系统提示：材料研发。",
            previous_active=None,
        )
        assert validation.ok is True, validation.code

        v3_registry = AlgorithmRegistry(
            (
                ProjectionBuilder(budget, algorithm_version="context-projection-v2"),
                ProjectionBuilder(budget, algorithm_version="context-projection-v3"),
            ),
            default_version="context-projection-v2",
        )
        v3_rebuilder = ProjectionRebuilder(
            repository=repo, archive=recorder, registry=v3_registry
        )
        rebuilt_v3 = await v3_rebuilder.rebuild(
            RebuildRequest(
                session_id=session_id,
                thread_id=thread_id,
                from_seq=realtime.from_seq,
                to_seq=realtime.to_seq,
                algorithm_version="context-projection-v3",
            )
        )
        v3_persisted = rebuilt_v3.projection
        assert v3_persisted.algorithm_version == "context-projection-v3"
        assert v3_persisted.content_hash != persisted.content_hash
        assert (await repo.get_projection(persisted.projection_id)) is not None
        v3_validation = await validator.validate(
            v3_persisted,
            await repo.slots_for(v3_persisted.projection_id),
            candidate=v3_persisted,
            messages=timeline_messages,
            tail_messages=[
                m
                for m in timeline_messages
                if m.id == v3_persisted.tail_start_message_id
            ],
            system_prompt="系统提示：材料研发。",
            previous_active=None,
        )
        assert v3_validation.ok is True, v3_validation.code

        # Persist v2 active via repository, then read through fresh reader: version preserved.
        await repo.activate(thread_id, persisted.projection_id)
        fresh_repo = PostgresProjectionRepository(cp_pool)
        loaded_active = await fresh_repo.get_active(thread_id)
        assert loaded_active is not None
        assert loaded_active.algorithm_version == "context-projection-v2"
        assert loaded_active.content_text == realtime.content_text

        with pytest.raises(UnknownAlgorithmVersionError):
            await rebuilder.rebuild(
                RebuildRequest(
                    session_id=session_id,
                    thread_id=thread_id,
                    from_seq=realtime.from_seq,
                    to_seq=realtime.to_seq,
                    algorithm_version="missing-version",
                )
            )
        v3_only_registry = AlgorithmRegistry(
            (ProjectionBuilder(budget, algorithm_version="context-projection-v3"),),
            default_version="context-projection-v3",
        )
        compactor_after_upgrade = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.99, tail_fraction=0.05),
            repository=fresh_repo,
            sequence_lookup=sequence_lookup,
            trajectory=capture,
            context_budget=budget,
            content_reader=TrajectoryContentReader(capture),
            algorithm_registry=v3_only_registry,
        )
        recovered = await compactor_after_upgrade.view_for(
            {**state, "messages": timeline_messages},
            "系统提示：材料研发。",
            [],
            thread_id=thread_id,
        )
        assert recovered is not None
        assert recovered.compacted_now is False
        assert recovered.projection.algorithm_version == "context-projection-v2"
        assert recovered.projection.content_text == realtime.content_text
        await pg_env.clean_thread(thread_id)

    async def test_pg_manual_focus_rebuild_keeps_hash_validation_and_idempotency(
        self, pg_env: PgRebuildEnvironment
    ) -> None:
        assert pg_env.cp_pool is not None
        assert pg_env.archive_pool is not None
        cp_pool = pg_env.cp_pool
        archive_pool = pg_env.archive_pool
        repo = PostgresProjectionRepository(cp_pool)
        await repo.setup()

        objects = PgRebuildObjectStore()
        recorder = PostgresArchiveRecorder(archive_pool, objects)
        sequence_lookup = PostgresArchiveSequenceLookup(archive_pool)
        budget = ContextBudget(max_tokens=2000, tool_output_max_chars=12000)
        compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.55, tail_fraction=0.20),
            repository=InMemoryProjectionRepository(),
            sequence_lookup=sequence_lookup,
            trajectory=ArchiveCapture(recorder),
            context_budget=budget,
            content_reader=TrajectoryContentReader(
                ArchiveCapture(recorder)
            ),
            algorithm_registry=AlgorithmRegistry.default(budget),
        )
        session_id = uuid4()
        thread_id = f"pg-focus-{session_id}"
        messages: list[AnyMessage] = [
            HumanMessage(
                content="研发目标：复合材料固化评估。拉伸速率不得超过 50 mm/min。",
                id="pgf-u1",
            ),
            AIMessage(content="确认采用方法 A，拉伸速率上限 50 mm/min。", id="pgf-a1"),
            ToolMessage(
                content="固化曲线实测数据：峰值温度 62 度，固化度 96.4%，残单 0.08%。" * 25,
                tool_call_id="pgf-tc1",
                id="pgf-t1",
            ),
            HumanMessage(content="补充约束：环境湿度不得超过 60%。" + "说明" * 200, id="pgf-u2"),
            AIMessage(content="收到，湿度上限 60%。", id="pgf-a2"),
            HumanMessage(content="后续问题：当前有效约束有哪些？" + "背景" * 300, id="pgf-u3"),
        ]
        state: dict[str, Any] = {
            "messages": messages,
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-pg-focus",
            "request_id": "req-pg-focus",
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        view = await compactor.view_for(
            state,
            "系统提示：材料研发。",
            [],
            thread_id=thread_id,
            trigger_source="manual",
            focus="固化温度与湿度约束",
        )
        assert view is not None and view.compacted_now is True
        realtime = view.projection
        assert realtime.audit_metadata.get("focus") == "固化温度与湿度约束"

        rebuilder = ProjectionRebuilder(
            repository=repo,
            archive=recorder,
            registry=AlgorithmRegistry.default(budget),
        )
        request = RebuildRequest(
            session_id=session_id,
            thread_id=thread_id,
            from_seq=realtime.from_seq,
            to_seq=realtime.to_seq,
        )
        first = await rebuilder.rebuild(request)
        second = await rebuilder.rebuild(request)
        backfill_first = await rebuilder.backfill(
            BackfillRequest(
                session_id=session_id,
                thread_id=thread_id,
                algorithm_version="context-projection-v2",
            )
        )
        backfill_second = await rebuilder.backfill(
            BackfillRequest(
                session_id=session_id,
                thread_id=thread_id,
                algorithm_version="context-projection-v2",
            )
        )
        assert first.inserted is True and first.activated is False
        assert second.inserted is False and second.activated is False
        assert backfill_first.results[0].inserted is False
        assert backfill_second.results[0].inserted is False
        persisted = second.projection
        assert persisted.projection_id == realtime.projection_id
        assert persisted.content_hash == realtime.content_hash
        assert persisted.content_text == realtime.content_text
        assert await repo.get_active(thread_id) is None

        records = await recorder.list_records(session_id)
        timeline_messages = [
            entry.message
            for entry in CanonicalTimeline(records).for_actor(
                session_id, "main_assistant", "main"
            )
        ]
        validator = ProjectionValidator(
            budget,
            sequence_lookup,
            AlgorithmRegistry(
                (
                    ProjectionBuilder(budget),
                    ProjectionBuilder(budget, algorithm_version="context-projection-v3"),
                ),
                default_version="context-projection-v2",
            ),
        )
        slots = await repo.slots_for(persisted.projection_id)
        validation = await validator.validate(
            persisted,
            slots,
            candidate=realtime,
            messages=timeline_messages,
            tail_messages=[
                m for m in timeline_messages if m.id == persisted.tail_start_message_id
            ],
            system_prompt="系统提示：材料研发。",
            previous_active=None,
        )
        assert validation.ok is True, validation.code

        repo_after_manual_row = ProjectionRebuilder(
            repository=repo,
            archive=recorder,
            registry=AlgorithmRegistry.default(budget),
        )
        assert (await repo_after_manual_row.rebuild(request)).inserted is False
        await pg_env.clean_thread(thread_id)
