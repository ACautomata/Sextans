from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from adapter.storage.archive import InMemoryRawObjectStore
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import Field
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.model import ArchiveDraft, ArchiveUnavailable
from runtime.app.archive.postgres import PostgresArchiveRecorder
from runtime.app.compaction.model import (
    CompactionCircuit,
    CompactionConfig,
    CompactionScope,
    ProjectionBuildInput,
)
from runtime.app.compaction.projection import ProjectionBuilder
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import TrajectoryContentReader
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.graph import ReActGraph
from runtime.app.projection_store import (
    PostgresArchiveContentReader,
    PostgresArchiveSequenceLookup,
    PostgresProjectionRepository,
)
from runtime.app.skills.catalog import ToolCatalog


class PgSafetyObjectAdapter:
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


class PgKindFaultArchive:
    """ArchiveRecorder wrapper toggling failures for specific record kinds."""

    def __init__(self, inner: PostgresArchiveRecorder) -> None:
        self.inner = inner
        self.fail_kinds: set[str] = set()

    async def append(self, draft: ArchiveDraft):
        if draft.kind in self.fail_kinds:
            raise ConnectionError(f"injected pg archive fault for {draft.kind}")
        return await self.inner.append(draft)

    async def list_records(self, session_id: UUID):
        return await self.inner.list_records(session_id)


class PgSafetyModel(BaseChatModel):
    seen: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "pg-safety-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.seen.append(list(messages))
        msg = AIMessage(content=f"回复{len(self.seen)}", id=f"pg-safety-ai-{len(self.seen)}")
        return ChatResult(generations=[ChatGeneration(message=msg)])


class PgSafetyFixtures:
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

    @pytest.fixture
    async def session_pool(self) -> AsyncIterator[AsyncConnectionPool]:
        pool = AsyncConnectionPool(
            self.make_dsn("session"),
            open=False,
            kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": 0},
        )
        await pool.open()
        try:
            yield pool
        finally:
            await pool.close()


_pg_fixtures = PgSafetyFixtures()
session_pool = _pg_fixtures.session_pool


class TestPostgresCompactionSafetyPersistence:
    async def test_slots_and_circuit_state_persist_in_sql_across_instances(
        self, session_pool: AsyncConnectionPool
    ) -> None:
        repo1 = PostgresProjectionRepository(session_pool)
        await repo1.setup()
        await repo1.setup()
        repo2 = PostgresProjectionRepository(session_pool)
        thread_id = f"circuit-pg-{uuid4()}"
        session_id = uuid4()

        budget = ContextBudget(max_tokens=8000)
        builder = ProjectionBuilder(budget)
        covered = tuple(
            HumanMessage(content=f"历史约束 {index}", id=f"{thread_id}-{index}")
            for index in range(4)
        )
        projection, slots = builder.build(
            ProjectionBuildInput(
                scope=CompactionScope(
                    session_id=session_id,
                    thread_id=thread_id,
                    actor_kind="main_assistant",
                    actor_id="main",
                ),
                opening_message=covered[0],
                opening_record_id=None,
                opening_sequence=None,
                covered_messages=covered,
                tail_message_ids=("tail-1",),
                tail_start_message_id="tail-1",
                tail_start_sequence=20,
                last_covered_message_id=f"{thread_id}-3",
                from_seq=1,
                to_seq=10,
                replaced_record_ids=tuple(uuid4() for _ in range(4)),
                seq_by_record={},
            )
        )
        circuit = CompactionCircuit(
            thread_id=thread_id,
            consecutive_failures=3,
            circuit_open=True,
            failure_watermark=10,
            failure_input_count=4,
            failure_attempts=3,
            last_reason_code="compacted_archive_failed",
        )
        try:
            assert await repo2.get_active(thread_id) is None
            await repo1.save_candidate(projection, slots)
            # Candidate is persisted but invisible until explicitly activated.
            assert await repo2.get_active(thread_id) is None
            loaded_slots = await repo2.slots_for(projection.projection_id)
            assert loaded_slots == slots

            await repo1.activate(thread_id, projection.projection_id)
            active_in_repo2 = await repo2.get_active(thread_id)
            assert active_in_repo2 is not None
            assert active_in_repo2.projection_id == projection.projection_id

            await repo1.save_circuit(circuit)
            assert await repo2.load_circuit(thread_id) == circuit
            async with session_pool.connection() as conn:
                row = await (
                    await conn.execute(
                        "SELECT consecutive_failures, circuit_open "
                        "FROM runtime_checkpoint.context_compaction_circuit "
                        "WHERE thread_id = %s",
                        (thread_id,),
                    )
                ).fetchone()
            assert row["consecutive_failures"] == 3
            assert row["circuit_open"] is True
        finally:
            async with session_pool.connection() as conn:
                await conn.execute(
                    "DELETE FROM runtime_checkpoint.context_projection_active WHERE thread_id = %s",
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

    async def test_runtime_archive_failure_persists_failure_circuit_and_manual_recovery(
        self, session_pool: AsyncConnectionPool
    ) -> None:
        cp_pool = AsyncConnectionPool(
            PgSafetyFixtures.make_dsn("runtime_checkpoint"),
            open=False,
            kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": 0},
        )
        archive_pool = AsyncConnectionPool(
            PgSafetyFixtures.make_dsn("session"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await cp_pool.open()
        await archive_pool.open()
        session_id = uuid4()
        thread_id = f"safety-e2e-{uuid4()}"
        projection_repo = PostgresProjectionRepository(session_pool)
        try:
            await projection_repo.setup()
            checkpointer = AsyncPostgresSaver(cp_pool)
            await checkpointer.setup()
            recorder = PostgresArchiveRecorder(archive_pool, PgSafetyObjectAdapter())
            fault_archive = PgKindFaultArchive(recorder)
            fault_archive.fail_kinds.add("context.compacted")
            sequence_lookup = PostgresArchiveSequenceLookup(archive_pool)

            budget = ContextBudget(max_tokens=4000, tool_output_max_chars=12000)
            model = PgSafetyModel()
            graph = ReActGraph(
                model,
                catalog=ToolCatalog([]),
                checkpointer=checkpointer,
                context_budget=budget,
                archive=fault_archive,
                compaction_config=CompactionConfig(
                    trigger_fraction=0.70,
                    tail_fraction=0.20,
                    failure_threshold=3,
                ),
                projection_repository=projection_repo,
                archive_sequence_lookup=sequence_lookup,
            ).compile()
            state = {
                "messages": [
                    HumanMessage(
                        content="初始约束：水系体系。" + "约" * 2400,
                        id=f"{thread_id}-open",
                    ),
                    HumanMessage(
                        content="补充约束：" + "详" * 800,
                        id=f"{thread_id}-extra",
                    ),
                ],
                "session_id": str(session_id),
                "tenant_id": str(uuid4()),
                "user_id": str(uuid4()),
                "run_id": "run-pg-safety",
                "request_id": "req-pg-safety",
                "active_skills": [],
                "available_skills": [],
            }
            config = {"configurable": {"thread_id": thread_id}}
            await graph.aupdate_state(config, state, as_node="__start__")

            for _ in range(3):
                await graph.ainvoke({}, config=config)

            archived = await recorder.list_records(session_id)
            failures = [r for r in archived if r.kind == "context.compaction.failed"]
            compacted = [r for r in archived if r.kind == "context.compacted"]
            assert len(failures) == 3
            assert [r.payload["circuit_open"] for r in failures] == [False, False, True]
            assert all(r.payload["reason_code"] == "compacted_archive_failed" for r in failures)
            assert compacted == []
            assert await projection_repo.get_active(thread_id) is None

            reader_repo = PostgresProjectionRepository(session_pool)
            persisted_circuit = await reader_repo.load_circuit(thread_id)
            assert persisted_circuit is not None and persisted_circuit.circuit_open

            # 4th call skipped while open -> no 4th failure audit in Postgres.
            await graph.ainvoke({}, config=config)
            archived_4 = await recorder.list_records(session_id)
            assert len([r for r in archived_4 if r.kind == "context.compaction.failed"]) == 3

            # Fresh compactor instance on SQL store + manual reset recovers auto path.
            fault_archive.fail_kinds.discard("context.compacted")
            fresh_compactor = ContextCompactor(
                config=CompactionConfig(
                    trigger_fraction=0.70, tail_fraction=0.20, failure_threshold=3
                ),
                repository=projection_repo,
                sequence_lookup=PostgresArchiveSequenceLookup(archive_pool),
                trajectory=ArchiveCapture(recorder, max_retries=0),
                context_budget=budget,
                content_reader=TrajectoryContentReader(
                    ArchiveCapture(recorder, max_retries=0)
                ),
                algorithm_registry=AlgorithmRegistry.default(budget),
            )
            await fresh_compactor.reset_circuit(thread_id)
            state_now = dict((await graph.aget_state(config)).values)
            view = await fresh_compactor.view_for(
                state_now, "系统提示", [], thread_id=thread_id, trigger_source="auto"
            )
            assert view is not None and view.compacted_now is True
            assert await reader_repo.get_active(thread_id) is not None
            closed_circuit = await reader_repo.load_circuit(thread_id)
            assert closed_circuit is not None and not closed_circuit.circuit_open
            assert closed_circuit.consecutive_failures == 0
            archived_final = await recorder.list_records(session_id)
            assert len([r for r in archived_final if r.kind == "context.compacted"]) == 1
        finally:
            async with session_pool.connection() as conn:
                await conn.execute(
                    "DELETE FROM runtime_checkpoint.context_projection_active WHERE thread_id = %s",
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
            await archive_pool.close()
            await cp_pool.close()


class ReadOnlyFaultObjects:
    """ObjectStore adapter failing reads while allowing archive writes."""

    def __init__(self, inner: PgSafetyObjectAdapter) -> None:
        self.inner = inner

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        await self.inner.put(key, data, content_type)

    async def get(self, key: str) -> bytes:
        raise ConnectionError(f"injected object read outage for {key}")

    async def promote(self, staging_key: str, final_key: str) -> None:
        await self.inner.promote(staging_key, final_key)

    async def discard_staging(self, key: str) -> bool:
        return await self.inner.discard_staging(key)

    async def list_keys(self, prefix: str) -> list[str]:
        return await self.inner.list_keys(prefix)


class TestPostgresContentReaderSafety:
    async def test_pg_content_reader_read_outage_falls_back_and_persists_failure(
        self, session_pool: AsyncConnectionPool
    ) -> None:

        archive_pool = AsyncConnectionPool(
            PgSafetyFixtures.make_dsn("session"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await archive_pool.open()
        session_id = uuid4()
        thread_id = f"pg-reader-{uuid4()}"
        repo = PostgresProjectionRepository(session_pool)
        try:
            await repo.setup()
            objects = PgSafetyObjectAdapter()
            recorder = PostgresArchiveRecorder(archive_pool, objects)
            trajectory = ArchiveCapture(recorder, max_retries=0)
            sequence_lookup = PostgresArchiveSequenceLookup(archive_pool)
            budget = ContextBudget(max_tokens=4000, tool_output_max_chars=12000)
            config = CompactionConfig(
                trigger_fraction=0.70, tail_fraction=0.20, failure_threshold=3
            )
            messages = [
                HumanMessage(
                    content=(
                        f"硬性约束第{index}条：温度不得超过 {40 + index} 度。"
                        f"批次 B-{index} 实测读数为 {index}.5 MPa。" * 8
                    ),
                    id=f"{thread_id}-{index}",
                )
                for index in range(10)
            ]
            messages.append(HumanMessage(content="最新指令", id=f"{thread_id}-tail"))
            state: dict[str, Any] = {
                "messages": messages,
                "session_id": str(session_id),
                "tenant_id": str(uuid4()),
                "user_id": str(uuid4()),
                "run_id": "run-pg-reader",
                "request_id": "req-pg-reader",
                "actor_kind": "main_assistant",
                "actor_id": "main",
            }

            healthy_compactor = ContextCompactor(
                config=config,
                repository=repo,
                sequence_lookup=sequence_lookup,
                trajectory=trajectory,
                context_budget=budget,
                algorithm_registry=AlgorithmRegistry.default(budget),
                content_reader=PostgresArchiveContentReader(archive_pool, objects),
            )
            view1 = await healthy_compactor.view_for(
                state, "系统提示", [], thread_id=thread_id, trigger_source="manual"
            )
            assert view1 is not None and view1.compacted_now, [
                (r.kind, r.payload) for r in await recorder.list_records(session_id)
            ]

            grown = dict(state)
            grown["messages"] = [
                *messages,
                HumanMessage(
                    content="追加约束：压力不得超过 6 MPa。" + "压" * 300,
                    id=f"{thread_id}-extra",
                ),
                HumanMessage(
                    content="追加实测：温度为 41.2 °C。" + "测" * 300,
                    id=f"{thread_id}-extra2",
                ),
            ]
            degraded_compactor = ContextCompactor(
                config=config,
                repository=repo,
                sequence_lookup=sequence_lookup,
                trajectory=trajectory,
                context_budget=budget,
                algorithm_registry=AlgorithmRegistry.default(budget),
                content_reader=PostgresArchiveContentReader(
                    archive_pool, ReadOnlyFaultObjects(objects)
                ),
            )
            view2 = await degraded_compactor.view_for(
                grown, "系统提示", [], thread_id=thread_id, trigger_source="manual"
            )

            assert view2 is not None and not view2.compacted_now
            assert view2.projection.projection_id == view1.projection.projection_id
            active = await repo.get_active(thread_id)
            assert active is not None and active.projection_id == view1.projection.projection_id
            circuit = await repo.load_circuit(thread_id)
            assert circuit is not None and circuit.consecutive_failures == 1
            archived = await recorder.list_records(session_id)
            failures = [r for r in archived if r.kind == "context.compaction.failed"]
            assert len(failures) == 1
            assert failures[0].payload["reason_code"] == "projection_build_failed"
            assert failures[0].payload["fallback_view"] == "previous_projection"

            # Direct reader contract: read outage raises ArchiveUnavailable.
            reader = PostgresArchiveContentReader(archive_pool, ReadOnlyFaultObjects(objects))
            with pytest.raises(ArchiveUnavailable):
                await reader.content_records(
                    session_id,
                    actor_kind="main_assistant",
                    actor_id="main",
                    record_ids=list(view1.projection.replaced_record_ids),
                    tool_call_ids=[],
                    to_seq=view1.projection.to_seq,
                )
        finally:
            async with session_pool.connection() as conn:
                await conn.execute(
                    "DELETE FROM runtime_checkpoint.context_projection_active WHERE thread_id = %s",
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
            await archive_pool.close()
