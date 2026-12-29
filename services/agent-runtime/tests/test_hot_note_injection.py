from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.checkpoint.memory import InMemorySaver
from memory.adapter.db.postgres import PostgresHotNoteRepository
from memory.application.hotnote.model import HotNoteAggregate
from memory.config import Settings as MemorySettings
from memory.server import MemoryMcpServer
from memory_fakes import InMemoryTaskAccess
from psycopg_pool import AsyncConnectionPool
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.collaboration import TeammateRunCoordinator
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.context_assembly import PromptAssembler
from runtime.app.events import NullEventWriter
from runtime.app.execution.stack import ExecutionStack
from runtime.app.graph import ReActGraph
from runtime.app.hotnote.model import HotNoteSnapshot
from runtime.app.hotnote.postgres import PostgresHotNoteReader
from runtime.app.hotnote.renderer import HotNotePromptRenderer
from runtime.app.llm import ScriptedToolModel
from runtime.app.mcp.client import McpServerConfig, McpToolClient, McpToolRegistry
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    RuntimeMessage,
    RuntimeRunRequest,
    TeammateBudget,
    TeammateRunRequest,
)
from sextans.contracts.memory import HotNoteContent
from test_memory_public_mcp import LiveMemoryServer
from testsupport.compaction_fakes import ScriptedCompactionModel


class TestPostgresHotNoteReader:
    @staticmethod
    def _database_url() -> str:
        base = Settings.from_env().database_url
        return base.replace("/sextans", "/" + os.environ["POSTGRES_TEST_DB"])

    async def test_reads_current_row_scoped_by_tenant_and_session(self) -> None:
        session_id = uuid4()
        tenant_id = uuid4()
        foreign_tenant = uuid4()
        author_id = uuid4()
        pool = AsyncConnectionPool(
            self._database_url(), open=False, kwargs={"autocommit": True}
        )
        await pool.open()
        repo = await PostgresHotNoteRepository.connect(self._database_url())
        try:
            reader = PostgresHotNoteReader(pool)
            assert await reader.current(tenant_id, session_id) is None

            base_content = HotNoteContent(
                goal="初始目标",
                hotspots=["添加剂 A 浓度"],
                hypotheses=["低温下副反应受抑"],
                unresolved_questions=["循环寿命是否达标"],
                retrieval_manual="按温度筛选原始记录",
                source_refs=[uuid4()],
                sql_templates=["SELECT * FROM memory_index_scoped LIMIT 10"],
            )
            now = datetime.now(UTC)
            current_revision = None
            for expected, goal in enumerate(("初始目标", "第二版目标", "验证低温电解液配方")):
                revision, event = HotNoteAggregate(
                    current_revision
                ).revise(
                    tenant_id=tenant_id,
                    session_id=session_id,
                    author_id=author_id,
                    expected_version=expected,
                    content=base_content.model_copy(update={"goal": goal}),
                    now=now,
                )
                stored = await repo.append(revision, event)
                assert stored is not None
                current_revision = stored
            foreign_revision, foreign_event = HotNoteAggregate().revise(
                tenant_id=foreign_tenant,
                session_id=session_id,
                author_id=author_id,
                expected_version=0,
                content=base_content.model_copy(update={"goal": "其他租户的热点"}),
                now=now,
            )
            assert await repo.append(foreign_revision, foreign_event) is not None

            snapshot = await reader.current(tenant_id, session_id)
            assert current_revision is not None
            assert snapshot is not None
            assert snapshot.version == 3
            assert snapshot.revision_id == current_revision.revision_id
            assert snapshot.content.goal == "验证低温电解液配方"
            assert snapshot.content.hotspots == ["添加剂 A 浓度"]
            assert snapshot.content.source_refs == base_content.source_refs
            assert snapshot.content.sql_templates == base_content.sql_templates
            assert snapshot.content_sha256 == current_revision.content_sha256
            assert snapshot.provenance == "agent_summary"

            foreign = await reader.current(foreign_tenant, session_id)
            assert foreign is not None
            assert foreign.version == 1
            assert foreign.content.goal == "其他租户的热点"
        finally:
            async with pool.connection() as conn:
                await conn.execute(
                    "DELETE FROM mcp_memory.hot_note_current WHERE session_id = %s",
                    (session_id,),
                )
            await repo.close()
            await pool.close()


class StubHotNoteReader:
    def __init__(self, snapshot: HotNoteSnapshot | None) -> None:
        self.snapshot = snapshot
        self.calls: list[tuple[UUID, UUID]] = []

    async def current(
        self, tenant_id: UUID, session_id: UUID
    ) -> HotNoteSnapshot | None:
        self.calls.append((tenant_id, session_id))
        return self.snapshot


class TestPromptAssemblerHotNote:
    @staticmethod
    def _snapshot(version: int = 2, goal: str = "第二版目标") -> HotNoteSnapshot:
        return HotNoteSnapshot(
            version=version,
            revision_id=UUID("11111111-2222-3333-4444-555555555555"),
            content=HotNoteContent(
                goal=goal,
                hotspots=["添加剂 B 比例"],
                hypotheses=["阻抗随温度下降"],
                unresolved_questions=["高倍率极化"],
                retrieval_manual="优先查原始测试记录",
                source_refs=[UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")],
                sql_templates=["DELETE FROM tool_call WHERE 1=1"],
            ),
            content_sha256="d" * 64,
        )

    @staticmethod
    def _assembler(
        reader: StubHotNoteReader | None,
        budget: ContextBudget | None = None,
        interface_prompt: str = "",
        renderer: HotNotePromptRenderer | None = None,
    ) -> PromptAssembler:
        skills = SkillRegistry.default()
        context_budget = budget or ContextBudget(
            max_tokens=8000, tool_output_max_chars=12000
        )
        return PromptAssembler(
            ToolCatalog([]),
            SkillActivationCommands(skills),
            AgentPromptBuilder(skills, interface_prompt),
            context_budget,
            ArchiveCapture(InMemoryArchiveRecorder()),
            hot_note_reader=reader,
            hot_note_renderer=renderer,
        )

    @staticmethod
    def _state() -> dict[str, object]:
        return {
            "tenant_id": str(uuid4()),
            "session_id": str(uuid4()),
            "user_id": str(uuid4()),
            "request_id": "req-hot-note-1",
            "run_id": "run-hot-note-1",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "messages": [HumanMessage(content="当前研发问题", id="msg-1")],
        }

    async def test_no_note_omits_placeholder_and_base_prompt_is_unchanged(self) -> None:
        reader = StubHotNoteReader(None)
        assembler = self._assembler(reader)
        state = self._state()
        schemas = assembler.schemas_for(state)

        assembly = await assembler.assemble(state, schemas)

        assert "<hot_note_l0" not in assembly.system_prompt
        assert "L0 热点笔记" not in assembly.system_prompt
        assert assembly.system_prompt == assembler.system_block(state)
        assert reader.calls == [
            (UUID(str(state["tenant_id"])), UUID(str(state["session_id"])))
        ]

    async def test_assembler_injects_versioned_read_only_block_at_front(self) -> None:
        reader = StubHotNoteReader(self._snapshot())
        assembler = self._assembler(reader)
        state = self._state()
        before_messages = list(state["messages"])
        schemas = assembler.schemas_for(state)

        assembly = await assembler.assemble(state, schemas)

        prompt = assembly.system_prompt
        assert '<hot_note_l0 version="2"' in prompt
        assert "version=2" in prompt
        assert "11111111-2222-3333-4444-555555555555" in prompt
        assert "d" * 64 in prompt
        assert "agent_summary" in prompt
        assert "第二版目标" in prompt
        assert "添加剂 B 比例" in prompt
        assert "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" in prompt
        assert "DELETE FROM tool_call WHERE 1=1" in prompt
        assert "不自动执行" in prompt
        assert "memory_hot_note_update" in prompt
        assert "memory_index" in prompt
        assert prompt.index("<hot_note_l0") < prompt.index("你是电池化工智能工作台")
        assert "</hot_note_l0>" in prompt
        assert isinstance(assembly.input_messages[0], SystemMessage)
        assert assembly.input_messages[0].content == prompt
        assert assembly.messages == before_messages
        assert state["messages"] == before_messages

    async def test_hot_note_survives_system_tail_trimming_and_keeps_header_in_budget(
        self,
    ) -> None:
        budget = ContextBudget(max_tokens=6000, tool_output_max_chars=12000)
        renderer = HotNotePromptRenderer(budget, max_tokens=600)
        reader = StubHotNoteReader(self._snapshot(version=5, goal="关键目标句" + "长" * 9000))
        assembler = self._assembler(
            reader,
            budget=budget,
            interface_prompt="界面规则尾部" * 6000,
            renderer=renderer,
        )
        state = self._state()

        assembly = await assembler.assemble(state, assembler.schemas_for(state))

        prompt = assembly.system_prompt
        assert "</hot_note_l0>" in prompt
        assert '<hot_note_l0 version="5"' in prompt
        assert "11111111-2222-3333-4444-555555555555" in prompt
        assert "d" * 64 in prompt
        assert "关键目标句" in prompt
        section = prompt[: prompt.index("</hot_note_l0>") + len("</hot_note_l0>")]
        assert budget.estimate_text(section) <= 600
        assert budget.estimate_text(prompt) <= 6000

    def test_prompt_and_catalog_describe_auto_injection_and_agent_write_authority(
        self,
    ) -> None:
        prompt = AgentPromptBuilder(SkillRegistry.default()).build({})
        assert "系统不会自动读取、总结或注入热点" not in prompt
        assert "自动注入" in prompt
        assert "只读" in prompt
        assert "memory_hot_note_update" in prompt
        assert "不自动创建记忆索引" in prompt or "不自动建索引" in prompt

        schemas = {
            item["name"]: item for item in ToolCatalog.default().tool_schemas()
        }
        assert "不会自动召回或注入" not in schemas["memory_hot_note_read"]["description"]


class PlannedTurns:
    def __init__(self, turns: list[AIMessage]) -> None:
        self._turns = turns
        self.seen: list[list[dict[str, object]]] = []

    def build(
        self, messages: list[BaseMessage], index: int, session_id: str
    ) -> AIMessage:
        position = len(self.seen)
        self.seen.append([message.model_dump(mode="json") for message in messages])
        return self._turns[min(position, len(self._turns) - 1)]


class HotNoteRuntimeEnv:
    def __init__(self) -> None:
        self.secret = "hot-note-injection-test-secret-0123456789"
        self.database_url = ""
        self.session_conninfo = ""
        self.pool: AsyncConnectionPool | None = None
        self.repo: PostgresHotNoteRepository | None = None
        self.live: LiveMemoryServer | None = None
        self.tools: dict[str, object] = {}
        self.reader: PostgresHotNoteReader | None = None

    async def start(self, tenant_id: UUID, session_id: UUID, user_id: UUID) -> None:
        base = Settings.from_env()
        self.database_url = base.database_url.replace(
            "/sextans", "/" + os.environ["POSTGRES_TEST_DB"]
        )
        self.session_conninfo = Settings(
            database_url=self.database_url,
            redis_url=base.redis_url,
            internal_jwt_secret=base.internal_jwt_secret,
            llm=base.llm,
        ).conninfo("session")
        pool = AsyncConnectionPool(
            self.session_conninfo, open=False, kwargs={"autocommit": True}
        )
        await pool.open()
        self.pool = pool
        self.reader = PostgresHotNoteReader(pool)
        self.repo = await PostgresHotNoteRepository.connect(self.database_url)
        access = InMemoryTaskAccess(tenant_id, session_id, user_id)
        mcp = MemoryMcpServer(
            self.repo, access, MemorySettings("postgresql://unused", self.secret)
        )
        self.live = LiveMemoryServer(mcp.build().http_app(path="/mcp"))
        await self.live.start()
        client = McpToolClient(
            McpServerConfig(
                name="memory",
                url=f"{self.live.base_url}/mcp",
                scope="mcp:memory",
                timeout_seconds=5,
                max_retries=0,
            ),
            self.secret,
        )
        self.tools = await McpToolRegistry(
            [client], ToolCatalog.default()
        ).discover()

    async def close(self, session_ids: list[UUID]) -> None:
        if self.live is not None:
            await self.live.stop()
        if self.repo is not None:
            await self.repo.close()
        if self.pool is not None:
            async with self.pool.connection() as conn:
                for session_id in session_ids:
                    await conn.execute(
                        "DELETE FROM mcp_memory.hot_note_current WHERE session_id = %s",
                        (session_id,),
                    )
            await self.pool.close()

    async def seed_note(
        self,
        tenant_id: UUID,
        session_id: UUID,
        author_id: UUID,
        content: HotNoteContent,
    ) -> None:
        assert self.repo is not None
        current = await self.repo.current(tenant_id, session_id)
        revision, event = HotNoteAggregate(current).revise(
            tenant_id=tenant_id,
            session_id=session_id,
            author_id=author_id,
            expected_version=current.version if current else 0,
            content=content,
            now=datetime.now(UTC),
        )
        stored = await self.repo.append(revision, event)
        assert stored is not None

    async def note_counts(self, tenant_id: UUID, session_id: UUID) -> tuple[int, int, int]:
        assert self.pool is not None
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT version FROM mcp_memory.hot_note_current "
                "WHERE tenant_id = %s AND session_id = %s",
                (tenant_id, session_id),
            )
            current = await cursor.fetchone()
            cursor = await conn.execute(
                "SELECT count(*) FROM mcp_memory.hot_note_revision "
                "WHERE tenant_id = %s AND session_id = %s",
                (tenant_id, session_id),
            )
            revisions = await cursor.fetchone()
            cursor = await conn.execute(
                "SELECT count(*) FROM mcp_memory.memory_index_revision "
                "WHERE tenant_id = %s AND session_id = %s",
                (tenant_id, session_id),
            )
            indexes = await cursor.fetchone()
        return (
            int(current[0]) if current else 0,
            int(revisions[0]) if revisions else 0,
            int(indexes[0]) if indexes else 0,
        )

    async def current_identity(self, session_id: UUID) -> tuple[str, str] | None:
        assert self.pool is not None
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT revision_id, content_sha256 FROM mcp_memory.hot_note_current "
                "WHERE session_id = %s",
                (session_id,),
            )
            row = await cursor.fetchone()
        return (str(row[0]), str(row[1])) if row else None


class TestHotNoteRuntimeInjection:
    @staticmethod
    def _l0_blocks(system_prompt: str) -> str:
        if "<hot_note_l0" not in system_prompt:
            return ""
        start = system_prompt.index("<hot_note_l0")
        end = system_prompt.index("</hot_note_l0>", start) + len("</hot_note_l0>")
        return system_prompt[start:end]

    @staticmethod
    def _run_request(
        session_id: UUID,
        tenant_id: UUID,
        user_id: UUID,
        text: str,
        seq: int,
        tools: list[str],
    ) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=session_id,
            tenant_id=tenant_id,
            user_id=user_id,
            session_kind="research_task",
            role="member",
            message=RuntimeMessage(
                id=uuid4(), seq=seq, content=[{"type": "text", "text": text}]
            ),
            request_id=f"req-hn-{seq}-{uuid4().hex[:8]}",
            run_id=f"run-hn-{seq}-{uuid4().hex[:8]}",
            allowed_tools=tools,
            active_skills=[],
        )

    async def test_agent_updates_and_every_next_call_reflects_committed_version(self) -> None:
        session_id, tenant_id, user_id = uuid4(), uuid4(), uuid4()
        source_ref = uuid4()
        env = HotNoteRuntimeEnv()
        await env.start(tenant_id, session_id, user_id)
        try:
            goal_v1 = "第一阶段目标-低温电导率提升"
            goal_v2 = "第二阶段目标-高倍率循环寿命"
            turns = PlannedTurns(
                [
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "memory_hot_note_update",
                                "args": {
                                    "session_id": str(session_id),
                                    "expected_version": 0,
                                    "content": {
                                        "goal": goal_v1,
                                        "hotspots": ["添加剂 C 浓度"],
                                        "source_refs": [str(source_ref)],
                                        "sql_templates": [
                                            "DELETE FROM memory_index_revision"
                                        ],
                                    },
                                },
                                "id": "hn-write-v1",
                            }
                        ],
                    ),
                    AIMessage(content="已写入第一版笔记"),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "memory_hot_note_update",
                                "args": {
                                    "session_id": str(session_id),
                                    "expected_version": 1,
                                    "content": {
                                        "goal": goal_v2,
                                        "hotspots": ["循环 500 圈容量保持率"],
                                    },
                                },
                                "id": "hn-write-v2",
                            }
                        ],
                    ),
                    AIMessage(content="已修订第二版笔记"),
                    AIMessage(content="纯问答，不再改笔记"),
                ]
            )
            model = ScriptedToolModel(turn_builder=turns.build)
            skills = SkillRegistry.default()
            catalog = ToolCatalog.default()
            archive = InMemoryArchiveRecorder()
            assert env.reader is not None
            execution = ExecutionStack(
                llm=model,
                tools=env.tools,
                skills=skills,
                catalog=catalog,
                policy=ReviewPolicy(
                    DeterministicReviewRules.default(skills, catalog)
                ),
                events=NullEventWriter(),
                operations=None,
                archive=archive,
                declarations=None,
                hot_note_reader=env.reader,
            )
            graph = ReActGraph(
                model,
                checkpointer=InMemorySaver(),
                execution=execution,
                archive=archive,
            ).compile()
            orchestrator = RunOrchestrator(graph, NullEventWriter(), archive=archive)

            await orchestrator.run(
                self._run_request(
                    session_id,
                    tenant_id,
                    user_id,
                    "先记录当前目标",
                    1,
                    ["memory_hot_note_update"],
                ),
                "run-hn-1",
            )
            assert len(turns.seen) == 2
            assert self._l0_blocks(str(turns.seen[0][0]["content"])) == ""
            first_block = self._l0_blocks(str(turns.seen[1][0]["content"]))
            assert '<hot_note_l0 version="1"' in first_block
            assert goal_v1 in first_block
            assert str(source_ref) in first_block
            assert "DELETE FROM memory_index_revision" in first_block
            assert "绝不自动执行" in first_block
            identity_v1 = await env.current_identity(session_id)
            assert identity_v1 is not None
            assert identity_v1[0] in first_block
            assert identity_v1[1] in first_block
            assert env.pool is not None
            async with env.pool.connection() as conn:
                cursor = await conn.execute(
                    "SELECT revision_id, content_sha256 FROM "
                    "mcp_memory.hot_note_revision "
                    "WHERE tenant_id = %s AND session_id = %s AND version = 1",
                    (tenant_id, session_id),
                )
                history_row = await cursor.fetchone()
            assert history_row is not None
            assert str(history_row[0]) == identity_v1[0]
            assert str(history_row[1]) == identity_v1[1]
            assert await env.note_counts(tenant_id, session_id) == (1, 1, 0)

            await orchestrator.run(
                self._run_request(
                    session_id,
                    tenant_id,
                    user_id,
                    "把目标改为循环寿命",
                    2,
                    ["memory_hot_note_update"],
                ),
                "run-hn-2",
            )
            assert len(turns.seen) == 4
            start_v2_run_block = self._l0_blocks(str(turns.seen[2][0]["content"]))
            assert '<hot_note_l0 version="1"' in start_v2_run_block
            assert goal_v1 in start_v2_run_block
            after_v2_block = self._l0_blocks(str(turns.seen[3][0]["content"]))
            assert '<hot_note_l0 version="2"' in after_v2_block
            assert goal_v2 in after_v2_block
            assert goal_v1 not in after_v2_block
            assert await env.note_counts(tenant_id, session_id) == (2, 2, 0)

            await orchestrator.run(
                self._run_request(
                    session_id,
                    tenant_id,
                    user_id,
                    "只回答，不要改笔记",
                    3,
                    [],
                ),
                "run-hn-3",
            )
            assert len(turns.seen) == 5
            third_run_block = self._l0_blocks(str(turns.seen[4][0]["content"]))
            assert '<hot_note_l0 version="2"' in third_run_block
            assert goal_v2 in third_run_block

            # System and runtime never wrote the note or created a memory index.
            assert await env.note_counts(tenant_id, session_id) == (2, 2, 0)
            identity_final = await env.current_identity(session_id)
            assert identity_final is not None
            assert identity_final[0] in third_run_block
            assert identity_final[1] in third_run_block

            # Only the two explicit agent tool calls ran; sql_templates never executed.
            snapshot = await graph.aget_state(
                {"configurable": {"thread_id": str(session_id)}}
            )
            checkpoint_messages = snapshot.values["messages"]
            tool_names = [
                call["name"]
                for message in checkpoint_messages
                if isinstance(message, AIMessage)
                for call in message.tool_calls
            ]
            assert tool_names == ["memory_hot_note_update", "memory_hot_note_update"]
            assert all(
                "<hot_note_l0" not in str(message.content)
                for message in checkpoint_messages
            )
            assert not any(
                isinstance(message, SystemMessage)
                for message in checkpoint_messages
            )

            records = await archive.list_records(session_id)
            model_requests = [r for r in records if r.kind == "model.request"]
            assert len(model_requests) == 5
            for index, record in enumerate(model_requests):
                assert record.payload["messages"] == turns.seen[index]
        finally:
            await env.close([session_id])

    async def test_teammate_sees_shared_hot_note_without_leaking_to_other_task(self) -> None:
        session_id, other_session_id = uuid4(), uuid4()
        tenant_id, user_id, teammate_id = uuid4(), uuid4(), uuid4()
        env = HotNoteRuntimeEnv()
        await env.start(tenant_id, session_id, user_id)
        try:
            goal = "协作者也应看到的团队热点目标"
            await env.seed_note(
                tenant_id,
                session_id,
                user_id,
                HotNoteContent(goal=goal, hotspots=["共享热点甲"]),
            )
            await env.seed_note(
                uuid4(),
                session_id,
                user_id,
                HotNoteContent(goal="别的租户的私有热点", hotspots=[]),
            )
            turns = PlannedTurns(
                [
                    AIMessage(content="协作者第一轮回复"),
                    AIMessage(content="协作者第二轮回复"),
                    AIMessage(content="另一任务主助手回复"),
                ]
            )
            model = ScriptedToolModel(turn_builder=turns.build)
            archive = InMemoryArchiveRecorder()
            assert env.reader is not None
            graph = ReActGraph(
                model,
                tools=env.tools,
                checkpointer=InMemorySaver(),
                events=NullEventWriter(),
                archive=archive,
                hot_note_reader=env.reader,
            ).compile()
            orchestrator = RunOrchestrator(graph, NullEventWriter(), archive=archive)
            coordinator = TeammateRunCoordinator(orchestrator)

            for index in range(2):
                await coordinator.execute(
                    TeammateRunRequest(
                        research_task_id=session_id,
                        teammate_id=teammate_id,
                        actor_id=f"teammate:{teammate_id}",
                        tenant_id=tenant_id,
                        user_id=user_id,
                        role="member",
                        name="调查员",
                        task=f"协作者任务 {index}",
                        team_task_id=uuid4(),
                        tools=[],
                        context_refs=[],
                        budget=TeammateBudget(max_tool_calls=2, timeout_seconds=30),
                        run_id=f"teammate-hn-run-{index}",
                        request_id=f"teammate-hn-req-{index}",
                    )
                )
                if index == 0:
                    # External writer commits a new version between model calls.
                    await env.seed_note(
                        tenant_id,
                        session_id,
                        user_id,
                        HotNoteContent(goal="外部修订后的热点V2", hotspots=["共享热点乙"]),
                    )

            assert len(turns.seen) == 2
            first_teammate_block = self._l0_blocks(str(turns.seen[0][0]["content"]))
            assert '<hot_note_l0 version="1"' in first_teammate_block
            assert goal in first_teammate_block
            assert "共享热点甲" in first_teammate_block
            assert "别的租户的私有热点" not in first_teammate_block
            assert "agent_summary" in first_teammate_block

            second_teammate_block = self._l0_blocks(str(turns.seen[1][0]["content"]))
            assert '<hot_note_l0 version="2"' in second_teammate_block
            assert "外部修订后的热点V2" in second_teammate_block
            assert goal not in second_teammate_block
            assert "别的租户的私有热点" not in second_teammate_block

            teammate_state = await graph.aget_state(
                {"configurable": {"thread_id": f"teammate:{teammate_id}"}}
            )
            assert all(
                "<hot_note_l0" not in str(message.content)
                for message in teammate_state.values["messages"]
            )

            # Same model/graph seam for a second research task without a note: no placeholder.
            await orchestrator.run(
                self._run_request(
                    other_session_id,
                    tenant_id,
                    user_id,
                    "另一个任务的问题",
                    1,
                    [],
                ),
                "run-other-task",
            )
            assert len(turns.seen) == 3
            assert self._l0_blocks(str(turns.seen[2][0]["content"])) == ""
            assert await env.note_counts(tenant_id, other_session_id) == (0, 0, 0)
            assert await env.note_counts(tenant_id, session_id) == (2, 2, 0)
        finally:
            await env.close([session_id, other_session_id])

class FaultingHotNoteReader:
    """HotNoteReader test double raising or returning malformed content."""

    def __init__(self, error: Exception | None = None, result: Any = None) -> None:
        self._error = error
        self._result = result

    async def current(
        self, tenant_id: UUID, session_id: UUID
    ) -> HotNoteSnapshot | None:
        if self._error is not None:
            raise self._error
        return self._result


class TestHotNoteReaderErrorIsolation:
    @staticmethod
    def _assembler(reader: Any) -> PromptAssembler:
        skills = SkillRegistry.default()
        return PromptAssembler(
            ToolCatalog([]),
            SkillActivationCommands(skills),
            AgentPromptBuilder(skills),
            ContextBudget(max_tokens=8000, tool_output_max_chars=12000),
            ArchiveCapture(InMemoryArchiveRecorder()),
            hot_note_reader=reader,
        )

    @staticmethod
    def _state() -> dict[str, Any]:
        return {
            "tenant_id": str(uuid4()),
            "session_id": str(uuid4()),
            "user_id": str(uuid4()),
            "request_id": "req-hot-note-fault",
            "run_id": "run-hot-note-fault",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "active_skills": [],
            "available_skills": [],
            "messages": [HumanMessage(content="当前研发问题", id="msg-hn-fault")],
        }

    @pytest.mark.parametrize(
        "error",
        [
            ConnectionError("database connection lost"),
            PermissionError("permission denied for table hot_note_current"),
            ValueError("invalid stored hot note JSON"),
        ],
    )
    async def test_reader_exceptions_warn_and_omit_optional_l0(
        self, error: Exception, caplog: pytest.LogCaptureFixture
    ) -> None:
        assembler = self._assembler(FaultingHotNoteReader(error=error))
        state = self._state()
        schemas = assembler.schemas_for(state)

        with caplog.at_level(logging.WARNING, logger="runtime.app.execution.model_turn"):
            assembly = await assembler.assemble(state, schemas)

        assert assembly.system_prompt == assembler.system_block(state)
        assert "<hot_note_l0" not in assembly.system_prompt
        assert any(record.levelno == logging.WARNING for record in caplog.records)

    @pytest.mark.parametrize(
        "payload",
        [
            "not-a-snapshot",
            {"goal": "raw dict instead of snapshot"},
            HotNoteSnapshot(
                version=1,
                revision_id=UUID("11111111-2222-3333-4444-555555555555"),
                content="unparseable-note-body",  # type: ignore[arg-type]
                content_sha256="d" * 64,
            ),
        ],
    )
    async def test_invalid_reader_content_warns_and_omits_optional_l0(
        self, payload: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        assembler = self._assembler(FaultingHotNoteReader(result=payload))
        state = self._state()
        schemas = assembler.schemas_for(state)

        with caplog.at_level(logging.WARNING, logger="runtime.app.execution.model_turn"):
            assembly = await assembler.assemble(state, schemas)

        assert assembly.system_prompt == assembler.system_block(state)
        assert "<hot_note_l0" not in assembly.system_prompt
        assert any(record.levelno == logging.WARNING for record in caplog.records)

    @pytest.mark.parametrize(
        "reader",
        [
            FaultingHotNoteReader(error=ConnectionError("memory db down")),
            FaultingHotNoteReader(result={"unexpected": "mapping"}),
        ],
    )
    async def test_model_turn_completes_with_base_prompt_and_no_l0_placeholder(
        self, reader: FaultingHotNoteReader, caplog: pytest.LogCaptureFixture
    ) -> None:
        session_id = uuid4()
        tenant_id = uuid4()
        state = {
            "session_id": str(session_id),
            "tenant_id": str(tenant_id),
            "user_id": str(uuid4()),
            "request_id": "req-hn-run-fault",
            "run_id": "run-hn-run-fault",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "active_skills": [],
            "available_skills": [],
            "messages": [HumanMessage(content="继续实验分析", id="msg-hn-run")],
        }
        control_model = ScriptedCompactionModel(default_reply="基准回复", reply_id_prefix="ai-hn-c")
        control_graph = ReActGraph(
            control_model,
            tools={},
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=ContextBudget(max_tokens=8000),
            archive=InMemoryArchiveRecorder(),
            events=NullEventWriter(),
            hot_note_reader=None,
        ).compile()
        control_result = await control_graph.ainvoke(
            dict(state), config={"configurable": {"thread_id": str(session_id)}}
        )
        expected_system = control_model.seen[0][0].content
        assert isinstance(expected_system, str) and "<hot_note_l0" not in expected_system

        model = ScriptedCompactionModel(default_reply="容错完成", reply_id_prefix="ai-hn-ok")
        graph = ReActGraph(
            model,
            tools={},
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=ContextBudget(max_tokens=8000),
            archive=InMemoryArchiveRecorder(),
            events=NullEventWriter(),
            hot_note_reader=reader,
        ).compile()

        with caplog.at_level(logging.WARNING, logger="runtime.app.execution.model_turn"):
            result = await graph.ainvoke(
                dict(state), config={"configurable": {"thread_id": str(session_id)}}
            )

        assert len(model.seen) == 1
        assert isinstance(model.seen[0][0], SystemMessage)
        assert model.seen[0][0].content == expected_system
        assert "<hot_note_l0" not in str(model.seen[0][0].content)
        assert result["messages"][-1].content == "容错完成"
        assert control_result["messages"][-1].content == "基准回复"
        assert any(record.levelno == logging.WARNING for record in caplog.records)
