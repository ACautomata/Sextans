from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from adapter.storage.archive import InMemoryRawObjectStore
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
)
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import Field
from runtime.app.archive.model import ArchiveActor, ArchiveDraft
from runtime.app.archive.postgres import PostgresArchiveRecorder
from runtime.app.compaction.model import CompactionConfig, CompactionScope, ProjectionBuildInput
from runtime.app.compaction.projection import ProjectionBuilder
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.events import NullEventWriter
from runtime.app.graph import ReActGraph
from runtime.app.projection_store import (
    PostgresArchiveSequenceLookup,
    PostgresProjectionRepository,
)
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from sextans.contracts import RuntimeMessage, RuntimeRunRequest


class MemoryObjectAdapter:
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


class CompactionPostgresFixtures:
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
    async def session_pool(self) -> AsyncIterator[AsyncConnectionPool]:
        pool = AsyncConnectionPool(
            self.make_dsn("session"), open=False, kwargs={"autocommit": True}
        )
        await pool.open()
        try:
            yield pool
        finally:
            await pool.close()

    @pytest.fixture
    async def projection_repo(
        self, session_pool: AsyncConnectionPool
    ) -> AsyncIterator[PostgresProjectionRepository]:
        repo = PostgresProjectionRepository(session_pool)
        await repo.setup()
        await repo.setup()
        async with session_pool.connection() as conn:
            await conn.execute("TRUNCATE runtime_checkpoint.context_projection CASCADE")
        yield repo
        async with session_pool.connection() as conn:
            await conn.execute("TRUNCATE runtime_checkpoint.context_projection CASCADE")

    def make_sample_projection(
        self,
        thread_id: str,
        from_seq: int,
        to_seq: int,
        marker: str,
        session_id: UUID,
    ) -> tuple[Any, tuple[Any, ...]]:
        budget = ContextBudget(max_tokens=8000)
        builder = ProjectionBuilder(budget)
        covered = tuple(
            HumanMessage(content=f"{marker} 历史 {index}", id=f"{thread_id}-{index}")
            for index in range(3)
        )
        data = ProjectionBuildInput(
            scope=CompactionScope(
                session_id=session_id,
                thread_id=thread_id,
                actor_kind="main_assistant",
                actor_id="main",
            ),
            opening_message=covered[0],
            opening_record_id=uuid4(),
            opening_sequence=from_seq,
            covered_messages=covered,
            tail_message_ids=("tail-1",),
            tail_start_message_id="tail-1",
            tail_start_sequence=to_seq + 1,
            last_covered_message_id=f"{thread_id}-2",
            from_seq=from_seq,
            to_seq=to_seq,
            replaced_record_ids=tuple(uuid4() for _ in range(3)),
            seq_by_record={},
        )
        projection, slots = builder.build(data)
        return projection, slots


_pg_fixtures = CompactionPostgresFixtures()
session_pool = _pg_fixtures.session_pool
projection_repo = _pg_fixtures.projection_repo
make_sample_projection = _pg_fixtures.make_sample_projection


class TestPostgresProjectionRepository:
    async def test_append_only_slots_active_pointer_and_thread_isolation(
        self,
        projection_repo: PostgresProjectionRepository,
        session_pool: AsyncConnectionPool,
    ) -> None:
        session_id = uuid4()
        p1, s1 = make_sample_projection("thread-a", 1, 10, "首轮", session_id)
        p2, s2 = make_sample_projection("thread-a", 1, 25, "二轮", session_id)
        pb, sb = make_sample_projection("thread-b", 1, 8, "协作者", session_id)

        assert await projection_repo.get_active("thread-a") is None
        stored1 = await projection_repo.save_candidate(p1, s1)
        assert stored1.projection_id == p1.projection_id
        await projection_repo.activate("thread-a", p1.projection_id)
        loaded = await projection_repo.get_projection(p1.projection_id)
        assert loaded is not None
        assert loaded.content_hash == p1.content_hash
        assert loaded.head_opening == p1.head_opening
        assert loaded.from_seq == 1 and loaded.to_seq == 10
        assert loaded.replaced_record_ids == p1.replaced_record_ids
        assert loaded.covered_message_ids == p1.covered_message_ids
        assert loaded.audit_metadata == p1.audit_metadata

        await projection_repo.save_candidate(p2, s2)
        await projection_repo.save_candidate(pb, sb)
        await projection_repo.activate("thread-b", pb.projection_id)
        await projection_repo.activate("thread-a", p2.projection_id)
        # Activating an older watermark must not regress thread-a pointer.
        await projection_repo.activate("thread-a", p1.projection_id)

        active_a = await projection_repo.get_active("thread-a")
        active_b = await projection_repo.get_active("thread-b")
        assert active_a is not None and active_a.projection_id == p2.projection_id
        assert active_b is not None and active_b.projection_id == pb.projection_id
        history_a = await projection_repo.list_projections("thread-a")
        assert [row.projection_id for row in history_a] == [
            p1.projection_id,
            p2.projection_id,
        ]
        await projection_repo.save_candidate(p2, s2)
        assert len(await projection_repo.list_projections("thread-a")) == 2

        async with session_pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT count(*) FROM runtime_checkpoint.context_projection_slot"
            )
            row = await cursor.fetchone()
            assert row[0] == 6

    async def test_archive_sequence_lookup_filters_actor_and_snapshots(
        self, session_pool: AsyncConnectionPool
    ) -> None:
        recorder = PostgresArchiveRecorder(session_pool, MemoryObjectAdapter())
        session_id = uuid4()
        actor_main = ArchiveActor(
            str(uuid4()),
            str(uuid4()),
            str(session_id),
            "run-1",
            kind="main_assistant",
            id="main",
        )
        actor_tm = ArchiveActor(
            str(uuid4()),
            str(uuid4()),
            str(session_id),
            "run-2",
            kind="teammate",
            id="teammate:abc",
        )
        main_draft = ArchiveDraft.create(
            actor=actor_main, kind="user.input", payload={"text": "主约束"}
        )
        snap_draft = ArchiveDraft.create(
            actor=actor_main, kind="model.request", payload={"messages": ["snapshot"]}
        )
        tm_draft = ArchiveDraft.create(
            actor=actor_tm, kind="user.input", payload={"text": "协作者约束"}
        )
        main_res = await recorder.append(main_draft)
        snap_res = await recorder.append(snap_draft)
        tm_res = await recorder.append(tm_draft)

        lookup = PostgresArchiveSequenceLookup(session_pool)
        found = await lookup.sequences_for(
            session_id,
            [main_res.record_id, snap_res.record_id, tm_res.record_id],
            actor_kind="main_assistant",
            actor_id="main",
        )
        assert found == {main_res.record_id: main_res.sequence}
        tm_found = await lookup.sequences_for(
            session_id,
            [tm_res.record_id],
            actor_kind="teammate",
            actor_id="teammate:abc",
        )
        assert tm_found == {tm_res.record_id: tm_res.sequence}


class PgRecordingModel(BaseChatModel):
    seen: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "pg-recording-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.seen.append(list(messages))
        msg = AIMessage(content=f"回答{len(self.seen)}", id=f"pg-ai-{len(self.seen)}")
        return ChatResult(generations=[ChatGeneration(message=msg)])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        msg = AIMessageChunk(content=f"回答{len(self.seen)}")
        yield ChatGenerationChunk(message=msg)


class TestPostgresEndToEndCompaction:
    async def test_full_runtime_against_postgres_archive_projection_and_checkpoint(
        self, session_pool: AsyncConnectionPool
    ) -> None:
        cp_pool = AsyncConnectionPool(
            CompactionPostgresFixtures.make_dsn("runtime_checkpoint"),
            open=False,
            kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": 0},
        )
        await cp_pool.open()
        archive_pool = AsyncConnectionPool(
            CompactionPostgresFixtures.make_dsn("session"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await archive_pool.open()
        try:
            checkpointer = AsyncPostgresSaver(cp_pool)
            await checkpointer.setup()
            objects = MemoryObjectAdapter()
            recorder = PostgresArchiveRecorder(archive_pool, objects)
            projection_repo = PostgresProjectionRepository(session_pool)
            await projection_repo.setup()
            sequence_lookup = PostgresArchiveSequenceLookup(archive_pool)

            budget = ContextBudget(max_tokens=4000, tool_output_max_chars=12000)
            model = PgRecordingModel()
            graph = ReActGraph(
                model,
                catalog=ToolCatalog([]),
                checkpointer=checkpointer,
                context_budget=budget,
                archive=recorder,
                compaction_config=CompactionConfig(
                    trigger_fraction=0.70, tail_fraction=0.20
                ),
                projection_repository=projection_repo,
                archive_sequence_lookup=sequence_lookup,
            ).compile()
            orchestrator = RunOrchestrator(graph, NullEventWriter(), archive=recorder)
            session_id = uuid4()
            for turn in range(3):
                text = f"第{turn}轮约束：保持水系体系。" + "细" * 1400
                request = RuntimeRunRequest(
                    session_id=session_id,
                    tenant_id=uuid4(),
                    user_id=uuid4(),
                    session_kind="research_task",
                    message=RuntimeMessage(
                        id=uuid4(), seq=turn + 1, content=[{"type": "text", "text": text}]
                    ),
                    request_id=f"req-pg-{turn}",
                    role="member",
                )
                await orchestrator.run(request, f"run-pg-{turn}")

            snapshot = await graph.aget_state(
                {"configurable": {"thread_id": str(session_id)}}
            )
            checkpoint_human = [
                m for m in snapshot.values["messages"] if isinstance(m, HumanMessage)
            ]
            assert len(checkpoint_human) == 3
            assert all("细" * 1400 in str(m.content) for m in checkpoint_human)

            active = await projection_repo.get_active(str(session_id))
            assert active is not None
            assert active.to_seq >= active.from_seq
            last_prompt = model.seen[-1]
            derived = [m for m in last_prompt if m.additional_kwargs.get("derived_context")]
            assert len(derived) == 1

            archived = await recorder.list_records(session_id)
            compacted = [r for r in archived if r.kind == "context.compacted"]
            assert compacted
            assert any(
                r.payload["projection_id"] == str(active.projection_id) for r in compacted
            )
            assert all("细" * 100 in r.payload_text or r.kind != "user.input" for r in archived)
        finally:
            await cp_pool.close()
            await archive_pool.close()
