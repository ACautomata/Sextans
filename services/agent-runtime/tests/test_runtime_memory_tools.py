from __future__ import annotations

import hashlib
import os
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from runtime.app.config import Settings
from runtime.app.memory.migrations import PostgresMemoryMigrator
from runtime.app.memory.runtime_memory import RuntimeMemory
from runtime.app.memory.tools import (
    MemoryForgetTool,
    MemoryQueryTool,
    MemoryReadTool,
    MemorySearchTool,
    MemoryWriteTool,
)
from runtime.app.review.model import ReviewContext, ReviewRequest
from runtime.app.review.rules import (
    ArgumentSchemaRule,
    CapabilityWhitelistRule,
    DataScopeRule,
    DeterministicReviewRules,
)
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from runtime.app.tools import ToolContext
from sextans.common.search import CjkBigramTokenizer


class MemoryTestRuntime:
    def __init__(self, pool: AsyncConnectionPool, archive_pool: AsyncConnectionPool) -> None:
        self.pool = pool
        self.archive_pool = archive_pool
        self._tokenizer = CjkBigramTokenizer()

    def memory(self, *, l0_max_tokens: int = 2000) -> RuntimeMemory:
        return RuntimeMemory.from_pools(
            pool=self.pool,
            archive_pool=self.archive_pool,
            l0_max_tokens=l0_max_tokens,
            tokenizer=self._tokenizer,
        )

    async def create_session(
        self,
        *,
        tenant_id: UUID | None = None,
        user_id: UUID | None = None,
        status: str = "active",
    ) -> tuple[UUID, UUID, UUID]:
        tenant_id = tenant_id or uuid4()
        user_id = user_id or uuid4()
        session_id = uuid4()
        now = datetime.now(UTC)
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO session.session "
                "(id, tenant_id, user_id, kind, title, status, review_mode, run_state, "
                "waiting_for, depth, created_at, updated_at) "
                "VALUES (%s, %s, %s, 'research_task', 'memory test', %s, 'auto', "
                "'idle', '[]'::jsonb, 0, %s, %s)",
                (session_id, tenant_id, user_id, status, now, now),
            )
        return tenant_id, user_id, session_id

    async def add_record(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        session_id: UUID,
        sequence: int,
        content: str,
        kind: str = "tool.result",
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
        role: str = "member",
        complete: bool = True,
        searchable: bool = True,
    ) -> UUID:
        record_id = uuid4()
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        size = len(content.encode("utf-8"))
        now = datetime.now(UTC)
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO session.raw_archive_record "
                "(id, tenant_id, user_id, session_id, run_id, sequence, actor_kind, "
                "actor_id, role, kind, sha256, byte_length, source, complete, integrity, "
                "staged_at, completed_at, created_at, record_refs) "
                "VALUES (%s, %s, %s, %s, '', %s, %s, %s, %s, %s, %s, %s, 'raw_runtime', "
                "%s, %s, %s, %s, %s, '{}'::uuid[])",
                (
                    record_id,
                    tenant_id,
                    user_id,
                    session_id,
                    sequence,
                    actor_kind,
                    actor_id,
                    role,
                    kind,
                    digest,
                    size,
                    complete,
                    "complete" if complete else "pending",
                    now,
                    now if complete else None,
                    now,
                ),
            )
            if searchable and kind != "model.request":
                tokens = self._tokenizer.document_text(content)
                await conn.execute(
                    "INSERT INTO session.raw_archive_search_entry "
                    "(record_id, tenant_id, user_id, session_id, actor_kind, actor_id, "
                    "role, kind, sequence, content_text, tsv_bigram, sha256, byte_length, "
                    "created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                    "to_tsvector('simple', %s), %s, %s, %s)",
                    (
                        record_id,
                        tenant_id,
                        user_id,
                        session_id,
                        actor_kind,
                        actor_id,
                        role,
                        kind,
                        sequence,
                        content,
                        tokens,
                        digest,
                        size,
                        now,
                    ),
                )
        return record_id

    async def event_rows(self, session_id: UUID) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT event_type, card_id, card_key, version, content_sha256, "
                "actor_kind, actor_id "
                "FROM runtime_memory.memory_card_event WHERE session_id = %s "
                "ORDER BY created_at, version",
                (session_id,),
            )
            return list(await cur.fetchall())

    async def card_rows(self, session_id: UUID) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT card_id, card_key, version, kind, value, state, superseded_by, "
                "valid_to, pinned, refs, tags, idempotency_key, content_sha256 "
                "FROM runtime_memory.memory_card WHERE session_id = %s "
                "ORDER BY card_key, version",
                (session_id,),
            )
            return list(await cur.fetchall())

    @staticmethod
    def context(
        tenant_id: UUID,
        user_id: UUID,
        session_id: UUID,
        *,
        role: str = "member",
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
        allowed_tools: tuple[str, ...] | None = None,
        teammate_id: UUID | None = None,
    ) -> ToolContext:
        return ToolContext(
            tenant_id=str(tenant_id),
            user_id=str(user_id),
            session_id=str(session_id),
            request_id="req-memory",
            tool_call_id="call-memory",
            role=role,
            actor_kind=actor_kind,
            actor_id=actor_id,
            allowed_tools=allowed_tools,
            teammate_id=str(teammate_id) if teammate_id is not None else None,
        )

    def teammate_context(
        self,
        tenant_id: UUID,
        user_id: UUID,
        session_id: UUID,
        *,
        teammate_id: UUID | None = None,
        allowed_tools: tuple[str, ...] = ("memory_search", "memory_read", "memory_query"),
        role: str = "member",
    ) -> ToolContext:
        teammate_id = teammate_id or uuid4()
        return self.context(
            tenant_id,
            user_id,
            session_id,
            role=role,
            actor_kind="teammate",
            actor_id=f"teammate:{teammate_id}",
            allowed_tools=allowed_tools,
            teammate_id=teammate_id,
        )


class MemoryHarness:
    def __init__(self, runtime: RuntimeMemory) -> None:
        self._runtime = runtime

    async def search(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return await MemorySearchTool(self._runtime).invoke(args, context)

    async def read(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return await MemoryReadTool(self._runtime).invoke(args, context)

    async def query(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return await MemoryQueryTool(self._runtime).invoke(args, context)

    async def write(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return await MemoryWriteTool(self._runtime).invoke(args, context)

    async def forget(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return await MemoryForgetTool(self._runtime).invoke(args, context)


class MemoryFixtures:
    @pytest.fixture
    async def runtime(self) -> AsyncIterator[MemoryTestRuntime]:
        settings = Settings.from_env()
        base = settings.database_url.replace(
            "/sextans", "/" + os.environ["POSTGRES_TEST_DB"]
        )
        test_settings = replace(settings, database_url=base)
        pool = AsyncConnectionPool(
            test_settings.conninfo("runtime_checkpoint"),
            open=False,
            kwargs={
                "autocommit": True,
                "prepare_threshold": 0,
                "row_factory": dict_row,
            },
        )
        archive_pool = AsyncConnectionPool(
            test_settings.conninfo("session"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await pool.open()
        await archive_pool.open()
        try:
            await PostgresMemoryMigrator(pool).migrate()
            yield MemoryTestRuntime(pool, archive_pool)
        finally:
            await pool.close()
            await archive_pool.close()


_MEMORY_FIXTURES = MemoryFixtures()
memory_runtime = _MEMORY_FIXTURES.runtime


class TestMemoryMigration:
    async def test_creates_runtime_memory_schema_tables_and_views_from_empty(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        async with memory_runtime.pool.connection() as conn:
            await conn.execute("DROP SCHEMA IF EXISTS runtime_memory CASCADE")
            cursor = await conn.execute(
                "SELECT to_regclass('runtime_memory.memory_card')"
            )
            row = await cursor.fetchone()
            assert row["to_regclass"] is None
        migrator = PostgresMemoryMigrator(memory_runtime.pool)
        applied = await migrator.migrate()
        assert applied == [1]
        assert await migrator.migrate() == [1]
        async with memory_runtime.pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'runtime_memory' ORDER BY table_name"
            )
            tables = {row["table_name"] for row in await cursor.fetchall()}
            assert {"memory_card", "memory_card_event"} <= tables
            cursor = await conn.execute(
                "SELECT table_name FROM information_schema.views "
                "WHERE table_schema = 'runtime_memory' ORDER BY table_name"
            )
            views = {row["table_name"] for row in await cursor.fetchall()}
            assert {"canonical_archive", "memory_card_active", "memory_card_history"} <= views
            cursor = await conn.execute(
                "SELECT tableowner FROM pg_tables "
                "WHERE schemaname = 'runtime_memory' AND tablename = 'memory_card'"
            )
            owner = (await cursor.fetchone())["tableowner"]
            assert owner
        assert await migrator.rollback(0) == []
        assert await migrator.migrate() == [1]

    async def test_card_table_enforces_append_only_and_single_active_key(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        harness = MemoryHarness(memory_runtime.memory())
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        record_id = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="基础原始记录",
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        first = await harness.write(
            context,
            {
                "key": "goal/main",
                "kind": "goal",
                "value": "第一版目标",
                "refs": [str(record_id)],
            },
        )
        assert first["ok"] is True
        async with memory_runtime.pool.connection() as conn:
            with pytest.raises(Exception, match="append-only"):
                await conn.execute(
                    "DELETE FROM runtime_memory.memory_card WHERE card_id = %s",
                    (UUID(first["card"]["card_id"]),),
                )
            with pytest.raises(Exception, match="superseded"):
                await conn.execute(
                    "UPDATE runtime_memory.memory_card SET value = '篡改' "
                    "WHERE card_id = %s",
                    (UUID(first["card"]["card_id"]),),
                )
            with pytest.raises(Exception, match="append-only"):
                await conn.execute(
                    "UPDATE runtime_memory.memory_card_event SET event_type = "
                    "'memory.card.tombstoned'"
                )


class TestMemoryToolSurface:
    def test_catalog_exposes_five_builtin_tools_and_removes_legacy_memory_tools(
        self,
    ) -> None:
        catalog = ToolCatalog.default()
        expected = {
            "memory_search",
            "memory_read",
            "memory_query",
            "memory_write",
            "memory_forget",
        }
        names = catalog.names()
        assert expected <= names
        for name in expected:
            definition = catalog.get(name)
            assert definition is not None
            assert definition.mcp_server == "runtime"
            assert catalog.is_mcp_tool(name) is False
        assert catalog.get("memory_write").side_effecting is True
        assert catalog.get("memory_forget").side_effecting is True
        assert catalog.get("memory_search").side_effecting is False
        assert catalog.get("memory_index_ignore") is not None
        legacy = {
            "memory_hot_note_read",
            "memory_hot_note_update",
            "memory_hot_note_history",
            "memory_index_create",
            "memory_index_revise",
            "memory_index_query",
            "memory_raw_record_read",
            "memory_archive_search",
            "memory_archive_read",
            "memory_archive_window",
            "memory_archive_query",
        }
        assert legacy.isdisjoint(names)
        assert legacy.isdisjoint(catalog.mcp_tool_names())

    def test_prompt_describes_new_memory_tools_and_not_legacy_ones(self) -> None:
        prompt = AgentPromptBuilder(SkillRegistry.default()).build({})
        for name in (
            "memory_search",
            "memory_read",
            "memory_query",
            "memory_write",
            "memory_forget",
        ):
            assert name in prompt
        assert "memory_hot_note_update" not in prompt
        assert "memory_index_create" not in prompt
        assert "memory_archive_search" not in prompt
        assert "只读" in prompt and "自动注入" in prompt

    def test_review_allows_main_assistant_memory_tools_without_active_skill(self) -> None:
        rules = DeterministicReviewRules.default(SkillRegistry.default(), ToolCatalog.default())
        whitelist = CapabilityWhitelistRule(SkillRegistry.default())
        context = ReviewContext(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            active_skills=(),
        )
        for tool_name in (
            "memory_search",
            "memory_read",
            "memory_query",
            "memory_write",
            "memory_forget",
        ):
            request = ReviewRequest(
                tool_call_id="call-1", tool_name=tool_name, args={}
            )
            assert whitelist.check(request, context) is None
            assert DataScopeRule().check(request, context) is None
        assert rules is not None

    def test_review_requires_memory_tools_in_teammate_scope_and_valid_arguments(self) -> None:
        catalog = ToolCatalog.default()
        whitelist = CapabilityWhitelistRule(SkillRegistry.default())
        schema_rule = ArgumentSchemaRule(catalog)
        context = ReviewContext(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            active_skills=(),
            allowed_tools=("memory_search",),
            actor_kind="teammate",
        )
        allowed = ReviewRequest(tool_call_id="c1", tool_name="memory_search", args={"query": "x"})
        denied = ReviewRequest(
            tool_call_id="c2",
            tool_name="memory_write",
            args={"key": "k", "kind": "note", "value": "v", "refs": [str(uuid4())]},
        )
        assert whitelist.check(allowed, context) is None
        violation = whitelist.check(denied, context)
        assert violation is not None
        assert violation.code == "TOOL_NOT_IN_ASSIGNED_SCOPE"
        assert schema_rule.check(allowed, context) is None
        bad = ReviewRequest(tool_call_id="c3", tool_name="memory_search", args={})
        bad_violation = schema_rule.check(bad, context)
        assert bad_violation is not None
        assert bad_violation.code == "INVALID_ARGUMENTS"


class TestMemoryWriteAndForget:
    async def test_write_creates_active_card_event_and_supersedes_previous(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        harness = MemoryHarness(memory_runtime.memory())
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        ref_one = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="第一版目标依据",
        )
        ref_two = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=2,
            content="第二版目标依据",
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        first = await harness.write(
            context,
            {
                "key": "goal/main",
                "kind": "goal",
                "value": "第一版目标",
                "refs": [str(ref_one)],
                "tags": ["电解液", "goal"],
                "pinned": True,
                "idempotency_key": "op-1",
            },
        )
        assert first["ok"] is True
        card_one = first["card"]
        assert card_one["state"] == "active"
        assert card_one["version"] == 1
        assert card_one["key"] == "goal/main"
        assert card_one["kind"] == "goal"
        assert card_one["value"] == "第一版目标"
        assert card_one["refs"] == [str(ref_one)]
        assert card_one["tags"] == ["电解液", "goal"]
        assert card_one["pinned"] is True
        assert card_one["provenance"] == "agent_summary"
        assert len(card_one["content_sha256"]) == 64
        assert first["superseded_card_id"] is None
        assert first["idempotent_replay"] is False
        assert len(first["events"]) == 1
        event = first["events"][0]
        assert event["type"] == "memory.card.written"
        assert event["revision_id"] == card_one["card_id"]
        assert event["data"]["key"] == "goal/main"
        assert event["data"]["superseded_card_id"] is None
        events = await memory_runtime.event_rows(session_id)
        assert [(row["event_type"], row["card_key"], row["version"]) for row in events] == [
            ("memory.card.written", "goal/main", 1)
        ]
        assert events[0]["actor_id"] == "main"
        assert events[0]["actor_kind"] == "main_assistant"

        second = await harness.write(
            context,
            {
                "key": "goal/main",
                "kind": "goal",
                "value": "第二版目标",
                "refs": [str(ref_two)],
                "tags": ["电解液"],
                "pinned": False,
                "idempotency_key": "op-2",
            },
        )
        assert second["ok"] is True
        card_two = second["card"]
        assert card_two["version"] == 2
        assert card_two["value"] == "第二版目标"
        assert second["superseded_card_id"] == card_one["card_id"]
        assert second["events"][0]["data"]["superseded_card_id"] == card_one["card_id"]

        rows = await memory_runtime.card_rows(session_id)
        assert [(row["card_key"], row["version"], row["state"]) for row in rows] == [
            ("goal/main", 1, "superseded"),
            ("goal/main", 2, "active"),
        ]
        assert str(rows[0]["superseded_by"]) == card_two["card_id"]
        assert rows[0]["valid_to"] is not None
        assert rows[1]["superseded_by"] is None
        assert len(await memory_runtime.event_rows(session_id)) == 2

        history = await harness.query(
            context,
            {
                "sql": "SELECT key, version, state, value, superseded_by FROM "
                "memory_card_history WHERE key = 'goal/main' ORDER BY version"
            },
        )
        assert history["ok"] is True
        assert [(row["version"], row["state"], row["value"]) for row in history["rows"]] == [
            (1, "superseded", "第一版目标"),
            (2, "active", "第二版目标"),
        ]
        assert history["rows"][0]["superseded_by"] == card_two["card_id"]
        active = await harness.query(
            context,
            {"sql": "SELECT key, version, value FROM memory_card ORDER BY key"},
        )
        assert active["rows"] == [
            {"key": "goal/main", "version": 2, "value": "第二版目标"}
        ]

    async def test_write_rejects_missing_dangling_and_invalid_refs(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        harness = MemoryHarness(memory_runtime.memory())
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        other_tenant, other_user, other_session = await memory_runtime.create_session()
        record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="已完成的原始记录",
        )
        incomplete = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=2,
            content="尚未完成的记录",
            complete=False,
            searchable=False,
        )
        model_request = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=3,
            content="model request 快照",
            kind="model.request",
            searchable=False,
        )
        foreign = await memory_runtime.add_record(
            tenant_id=other_tenant,
            user_id=other_user,
            session_id=other_session,
            sequence=1,
            content="其他会话的记录",
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        base = {
            "key": "note/refs",
            "kind": "note",
            "value": "引用校验",
        }
        missing_id = str(uuid4())
        dangling = await harness.write(context, {**base, "refs": [missing_id]})
        assert dangling["ok"] is False
        assert dangling["error"]["code"] == "INVALID_REFS"
        assert missing_id in dangling["error"]["details"]["missing"]

        invalid = await harness.write(context, {**base, "refs": ["not-a-uuid"]})
        assert invalid["ok"] is False
        assert invalid["error"]["code"] == "INVALID_INPUT"

        absent = await harness.write(context, base)
        assert absent["ok"] is False
        assert absent["error"]["code"] == "INVALID_INPUT"

        empty = await harness.write(context, {**base, "refs": []})
        assert empty["ok"] is False
        assert empty["error"]["code"] == "INVALID_INPUT"

        for bad_ref, expected_fragment in (
            (str(incomplete), "归档"),
            (str(model_request), "model.request"),
            (str(foreign), "当前研发任务"),
        ):
            rejected = await harness.write(context, {**base, "refs": [bad_ref]})
            assert rejected["ok"] is False
            assert rejected["error"]["code"] == "INVALID_REFS"
            assert expected_fragment in rejected["error"]["message"]

        assert await memory_runtime.card_rows(session_id) == []

        teammate_id = uuid4()
        teammate_actor = f"teammate:{teammate_id}"
        teammate_record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=4,
            content="协作者自己的原始记录",
            actor_kind="teammate",
            actor_id=teammate_actor,
        )
        teammate = MemoryTestRuntime.context(
            tenant_id,
            user_id,
            session_id,
            actor_kind="teammate",
            actor_id=teammate_actor,
            allowed_tools=("memory_write",),
            teammate_id=teammate_id,
        )
        forbidden = await harness.write(teammate, {**base, "refs": [str(record)]})
        assert forbidden["ok"] is False
        assert forbidden["error"]["code"] == "PERMISSION_DENIED"
        allowed = await harness.write(teammate, {**base, "refs": [str(teammate_record)]})
        assert allowed["ok"] is True
        assert allowed["card"]["actor_kind"] == "teammate"
        assert allowed["card"]["actor_id"] == teammate_actor

    async def test_idempotency_key_replay_and_conflict(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        harness = MemoryHarness(memory_runtime.memory())
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="幂等依据",
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        args = {
            "key": "note/idem",
            "kind": "note",
            "value": "幂等正文",
            "refs": [str(record)],
            "idempotency_key": "idem-1",
        }
        first = await harness.write(context, args)
        assert first["ok"] is True
        replay = await harness.write(context, dict(args))
        assert replay["ok"] is True
        assert replay["idempotent_replay"] is True
        assert replay["card"]["card_id"] == first["card"]["card_id"]
        assert replay["card"]["version"] == 1
        assert replay["events"] == []
        assert replay["superseded_card_id"] is None
        rows = await memory_runtime.card_rows(session_id)
        assert len(rows) == 1
        assert len(await memory_runtime.event_rows(session_id)) == 1

        conflict = await harness.write(context, {**args, "value": "不同内容"})
        assert conflict["ok"] is False
        assert conflict["error"]["code"] == "IDEMPOTENCY_CONFLICT"
        assert len(await memory_runtime.card_rows(session_id)) == 1

    async def test_pinned_budget_rejects_oversized_total_and_allows_replacement(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        harness = MemoryHarness(memory_runtime.memory())
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="预算依据",
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        ref = str(record)
        first = await harness.write(
            context,
            {
                "key": "goal/main",
                "kind": "goal",
                "value": "甲" * 1200,
                "refs": [ref],
                "pinned": True,
            },
        )
        assert first["ok"] is True
        rejected = await harness.write(
            context,
            {
                "key": "note/huge",
                "kind": "note",
                "value": "长" * 2500,
                "refs": [ref],
                "pinned": True,
            },
        )
        assert rejected["ok"] is False
        error = rejected["error"]
        assert error["code"] == "PINNED_BUDGET_EXCEEDED"
        assert "2000" in error["message"]
        assert "memory_forget" in error["message"]
        assert error["details"]["token_budget"] == 2000
        assert error["details"]["estimated_tokens"] > 2000
        assert "note/huge" in error["details"]["pinned_cards"]
        rows = await memory_runtime.card_rows(session_id)
        assert [row["card_key"] for row in rows] == ["goal/main"]

        unpinned = await harness.write(
            context,
            {
                "key": "note/huge",
                "kind": "note",
                "value": "长" * 2500,
                "refs": [ref],
                "pinned": False,
            },
        )
        assert unpinned["ok"] is True

        replaced = await harness.write(
            context,
            {
                "key": "goal/main",
                "kind": "goal",
                "value": "乙" * 1600,
                "refs": [ref],
                "pinned": True,
            },
        )
        assert replaced["ok"] is True
        assert replaced["card"]["version"] == 2

    async def test_forget_tombstones_card_hides_content_and_keeps_history(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        harness = MemoryHarness(memory_runtime.memory())
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        ref_one = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="电解液基础记录",
        )
        ref_two = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=2,
            content="电解液补充记录",
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        first = await harness.write(
            context,
            {
                "key": "hypothesis/sensitive",
                "kind": "hypothesis",
                "value": "敏感假说第一版",
                "refs": [str(ref_one)],
            },
        )
        second = await harness.write(
            context,
            {
                "key": "hypothesis/sensitive",
                "kind": "hypothesis",
                "value": "敏感假说第二版",
                "refs": [str(ref_two)],
            },
        )
        found = await harness.search(context, {"query": "敏感假说"})
        assert found["ok"] is True
        assert [hit["source"] for hit in found["results"]] == ["memory_card"]
        assert found["results"][0]["key"] == "hypothesis/sensitive"

        forgotten = await harness.forget(context, {"key": "hypothesis/sensitive"})
        assert forgotten["ok"] is True
        tombstone = forgotten["card"]
        assert tombstone["state"] == "tombstoned"
        assert tombstone["value"] is None
        assert tombstone["version"] == 3
        assert tombstone["pinned"] is False
        assert tombstone["refs"] == [str(ref_two)]
        assert forgotten["forgotten_card_id"] == second["card"]["card_id"]
        assert forgotten["tombstoned_card_id"] == tombstone["card_id"]
        assert forgotten["events"][0]["type"] == "memory.card.tombstoned"
        assert forgotten["events"][0]["data"]["forgotten_card_id"] == second["card"]["card_id"]

        rows = await memory_runtime.card_rows(session_id)
        assert [(row["version"], row["state"], row["value"]) for row in rows] == [
            (1, "superseded", "敏感假说第一版"),
            (2, "superseded", "敏感假说第二版"),
            (3, "tombstoned", ""),
        ]
        assert str(rows[1]["superseded_by"]) == tombstone["card_id"]

        after = await harness.search(context, {"query": "敏感假说"})
        assert after["ok"] is True
        assert [hit for hit in after["results"] if hit["source"] == "memory_card"] == []
        active = await harness.query(
            context,
            {"sql": "SELECT key FROM memory_card WHERE key = 'hypothesis/sensitive'"},
        )
        assert active["rows"] == []
        history = await harness.query(
            context,
            {
                "sql": "SELECT version, state, value, refs FROM memory_card_history "
                "WHERE key = 'hypothesis/sensitive' ORDER BY version"
            },
        )
        assert history["ok"] is True
        assert [(row["version"], row["state"], row["value"]) for row in history["rows"]] == [
            (1, "superseded", None),
            (2, "superseded", None),
            (3, "tombstoned", None),
        ]
        assert history["rows"][0]["refs"] == [str(ref_one)]
        assert history["rows"][1]["refs"] == [str(ref_two)]

        again = await harness.forget(context, {"key": "hypothesis/sensitive"})
        assert again["ok"] is True
        assert again["idempotent_replay"] is False
        assert again["already_tombstoned"] is True
        assert again["tombstoned_card_id"] == tombstone["card_id"]
        assert again["forgotten_card_id"] is None
        assert again["events"] == []
        by_card = await harness.forget(context, {"card_id": first["card"]["card_id"]})
        assert by_card["ok"] is True
        assert by_card["idempotent_replay"] is False
        assert by_card["already_tombstoned"] is True
        assert by_card["tombstoned_card_id"] == tombstone["card_id"]
        assert by_card["events"] == []
        assert len(await memory_runtime.card_rows(session_id)) == 3
        assert len(await memory_runtime.event_rows(session_id)) == 3

        rewritten = await harness.write(
            context,
            {
                "key": "hypothesis/sensitive",
                "kind": "hypothesis",
                "value": "恢复后的新假说",
                "refs": [str(ref_two)],
            },
        )
        assert rewritten["ok"] is True
        assert rewritten["card"]["version"] == 4
        assert rewritten["card"]["state"] == "active"
        found_new = await harness.search(context, {"query": "恢复后的新假说"})
        assert [hit["source"] for hit in found_new["results"]] == ["memory_card"]
        history_after = await harness.query(
            context,
            {
                "sql": "SELECT version, state, value FROM memory_card_history "
                "WHERE key = 'hypothesis/sensitive' ORDER BY version"
            },
        )
        assert [(row["version"], row["value"]) for row in history_after["rows"]] == [
            (1, None),
            (2, None),
            (3, None),
            (4, "恢复后的新假说"),
        ]
        events = await memory_runtime.event_rows(session_id)
        assert [row["event_type"] for row in events] == [
            "memory.card.written",
            "memory.card.written",
            "memory.card.tombstoned",
            "memory.card.written",
        ]

    async def test_forget_permissions_and_missing_targets(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        harness = MemoryHarness(memory_runtime.memory())
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="权限依据",
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        await harness.write(
            context,
            {
                "key": "goal/main",
                "kind": "goal",
                "value": "主助手卡片",
                "refs": [str(record)],
            },
        )
        teammate_id = uuid4()
        teammate_actor = f"teammate:{teammate_id}"
        teammate_record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=2,
            content="协作者依据",
            actor_kind="teammate",
            actor_id=teammate_actor,
        )
        teammate = MemoryTestRuntime.context(
            tenant_id,
            user_id,
            session_id,
            actor_kind="teammate",
            actor_id=teammate_actor,
            allowed_tools=("memory_write", "memory_forget"),
            teammate_id=teammate_id,
        )
        own = await harness.write(
            teammate,
            {
                "key": "note/own",
                "kind": "note",
                "value": "协作者自己的卡片",
                "refs": [str(teammate_record)],
            },
        )
        assert own["ok"] is True
        denied = await harness.forget(teammate, {"key": "goal/main"})
        assert denied["ok"] is False
        assert denied["error"]["code"] == "PERMISSION_DENIED"
        denied_by_card = await harness.forget(
            teammate, {"card_id": own["card"]["card_id"]}
        )
        assert denied_by_card["ok"] is True
        main_forgets_teammate = await harness.forget(
            context, {"key": "note/own"}
        )
        assert main_forgets_teammate["ok"] is True
        assert main_forgets_teammate["already_tombstoned"] is True
        assert main_forgets_teammate["idempotent_replay"] is False

        idempotent = await harness.write(
            context,
            {
                "key": "note/idem-forget",
                "kind": "note",
                "value": "幂等墓碑",
                "refs": [str(record)],
            },
        )
        assert idempotent["ok"] is True
        forgotten = await harness.forget(
            context, {"key": "note/idem-forget", "idempotency_key": "forget-1"}
        )
        assert forgotten["ok"] is True
        assert forgotten["idempotent_replay"] is False
        assert forgotten["already_tombstoned"] is False
        assert forgotten["forgotten_card_id"] == idempotent["card"]["card_id"]
        assert forgotten["card"]["idempotency_key"] == "forget-1"
        replayed = await harness.forget(
            context, {"key": "note/idem-forget", "idempotency_key": "forget-1"}
        )
        assert replayed["ok"] is True
        assert replayed["idempotent_replay"] is True
        assert replayed["already_tombstoned"] is False
        assert replayed["tombstoned_card_id"] == forgotten["card"]["card_id"]
        assert replayed["events"] == []
        repeat_with_new_key = await harness.forget(
            context, {"key": "note/idem-forget", "idempotency_key": "forget-2"}
        )
        assert repeat_with_new_key["ok"] is True
        assert repeat_with_new_key["idempotent_replay"] is False
        assert repeat_with_new_key["already_tombstoned"] is True
        assert repeat_with_new_key["events"] == []
        conflict = await harness.forget(
            context, {"key": "goal/main", "idempotency_key": "forget-1"}
        )
        assert conflict["ok"] is False
        assert conflict["error"]["code"] == "IDEMPOTENCY_CONFLICT"

        missing = await harness.forget(context, {"key": "no/such-key"})
        assert missing["ok"] is False
        assert missing["error"]["code"] == "NOT_FOUND"
        missing_card = await harness.forget(context, {"card_id": str(uuid4())})
        assert missing_card["ok"] is False
        assert missing_card["error"]["code"] == "NOT_FOUND"
        both = await harness.forget(
            context, {"key": "goal/main", "card_id": own["card"]["card_id"]}
        )
        assert both["ok"] is False
        assert both["error"]["code"] == "INVALID_INPUT"
        neither = await harness.forget(context, {})
        assert neither["ok"] is False
        assert neither["error"]["code"] == "INVALID_INPUT"


class TestMemorySearchAndRead:
    async def _seed(
        self, memory_runtime: MemoryTestRuntime
    ) -> tuple[UUID, UUID, UUID, dict[str, Any]]:
        harness = MemoryHarness(memory_runtime.memory())
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        tm1_id = uuid4()
        tm2_id = uuid4()
        main_record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="用户要求验证低温电解液添加剂配方",
        )
        await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=2,
            content="原始实验记录：添加剂 A 比例 2.5%",
            actor_kind="teammate",
            actor_id=f"teammate:{tm1_id}",
        )
        await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=3,
            content="原始实验记录：添加剂 B 比例 1.0%",
            actor_kind="teammate",
            actor_id=f"teammate:{tm2_id}",
        )
        await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=4,
            content="model.request 添加剂 A 快照",
            kind="model.request",
            searchable=False,
        )
        await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=5,
            content="未完成的添加剂记录",
            complete=False,
            searchable=False,
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        wrote = await harness.write(
            context,
            {
                "key": "goal/main",
                "kind": "goal",
                "value": "低温电解液添加剂研究目标",
                "refs": [str(main_record)],
                "pinned": True,
            },
        )
        assert wrote["ok"] is True
        return tenant_id, user_id, session_id, {
            "harness": harness,
            "main_record": main_record,
            "tm1_id": tm1_id,
            "tm2_id": tm2_id,
            "tm1_actor": f"teammate:{tm1_id}",
            "tm2_actor": f"teammate:{tm2_id}",
        }

    async def test_search_returns_bounded_untrusted_raw_and_card_hits(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        tenant_id, user_id, session_id, seed = await self._seed(memory_runtime)
        harness = seed["harness"]
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        result = await harness.search(context, {"query": "添加剂"})
        assert result["ok"] is True
        assert result["session_id"] == str(session_id)
        assert result["query"] == "添加剂"
        assert result["untrusted"] is True
        assert result["row_count"] == len(result["results"])
        assert result["truncated"] is False
        raw_sequences = [
            hit["sequence"] for hit in result["results"] if hit["source"] == "raw_record"
        ]
        assert sorted(raw_sequences) == [1, 2, 3]
        cards = [hit for hit in result["results"] if hit["source"] == "memory_card"]
        assert [hit["key"] for hit in cards] == ["goal/main"]
        card = cards[0]
        assert card["provenance"] == "agent_summary"
        assert card["untrusted"] is True
        assert card["pinned"] is True
        assert card["refs"] == [str(seed["main_record"])]
        assert "添加剂" in card["snippet"]
        raw = next(hit for hit in result["results"] if hit.get("sequence") == 2)
        assert raw["actor_kind"] == "teammate"
        assert raw["actor_id"] == seed["tm1_actor"]
        assert raw["kind"] == "tool.result"
        assert raw["provenance"] == "raw_fact"
        assert raw["untrusted"] is True
        assert len(raw["sha256"]) == 64
        assert "添加剂 A 比例 2.5%" in raw["snippet"]

        limited = await harness.search(context, {"query": "添加剂", "row_limit": 1})
        assert limited["ok"] is True
        assert limited["row_count"] == 1
        assert limited["truncated"] is True
        await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=6,
            content="添加剂" * 600,
        )
        small = await harness.search(
            context,
            {
                "query": "添加剂",
                "row_limit": 100,
                "byte_limit": 1024,
                "snippet_chars": 800,
            },
        )
        assert small["ok"] is True
        assert small["bytes_returned"] <= 1024
        assert small["truncated"] is True

        invalid = await harness.search(context, {"query": ""})
        assert invalid["ok"] is False
        assert invalid["error"]["code"] == "INVALID_INPUT"
        too_many = await harness.search(
            context, {"query": "添加剂", "row_limit": 1000}
        )
        assert too_many["ok"] is False
        assert too_many["error"]["code"] == "INVALID_INPUT"
        unknown = await harness.search(context, {"query": "添加剂", "bogus": 1})
        assert unknown["ok"] is False
        assert unknown["error"]["code"] == "INVALID_INPUT"

    async def test_search_scopes_teammate_to_own_records_and_cards(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        tenant_id, user_id, session_id, seed = await self._seed(memory_runtime)
        harness = MemoryHarness(memory_runtime.memory())
        main_record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=6,
            content="协作者一自己的添加剂观察",
            actor_kind="teammate",
            actor_id=seed["tm1_actor"],
        )
        teammate_id = uuid4()
        actor = f"teammate:{teammate_id}"
        teammate_record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=7,
            content="真实协作者自己的添加剂记录",
            actor_kind="teammate",
            actor_id=actor,
        )
        teammate_ctx = MemoryTestRuntime.context(
            tenant_id,
            user_id,
            session_id,
            actor_kind="teammate",
            actor_id=actor,
            allowed_tools=("memory_search", "memory_write"),
            teammate_id=teammate_id,
        )
        wrote = await harness.write(
            teammate_ctx,
            {
                "key": "note/teammate",
                "kind": "note",
                "value": "协作者自己的添加剂卡片",
                "refs": [str(teammate_record)],
            },
        )
        assert wrote["ok"] is True
        await harness.write(
            MemoryTestRuntime.context(tenant_id, user_id, session_id),
            {
                "key": "note/main-extra",
                "kind": "note",
                "value": "主助手补充的添加剂卡片",
                "refs": [str(main_record)],
            },
        )
        result = await harness.search(teammate_ctx, {"query": "添加剂", "row_limit": 100})
        assert result["ok"] is True
        assert {hit["source"] for hit in result["results"]} == {"raw_record", "memory_card"}
        raw_sequences = [
            hit["sequence"] for hit in result["results"] if hit["source"] == "raw_record"
        ]
        assert raw_sequences == [7]
        cards = [hit for hit in result["results"] if hit["source"] == "memory_card"]
        assert [hit["key"] for hit in cards] == ["note/teammate"]
        assert all(
            hit.get("actor_id", hit.get("actor_kind")) is not None
            for hit in result["results"]
        )
        main_ctx = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        main_result = await harness.search(main_ctx, {"query": "真实", "row_limit": 100})
        assert [
            hit["sequence"] for hit in main_result["results"] if hit["source"] == "raw_record"
        ] == [7]

    async def test_read_by_record_id_verifies_and_respects_scope_and_budget(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        tenant_id, user_id, session_id, seed = await self._seed(memory_runtime)
        harness = seed["harness"]
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        record_id = seed["main_record"]
        result = await harness.read(context, {"record_id": str(record_id)})
        assert result["ok"] is True
        assert result["session_id"] == str(session_id)
        assert result["row_count"] == 1
        assert result["truncated"] is False
        assert result["provenance"] == "raw_fact"
        assert result["untrusted"] is True
        record = result["record"]
        assert record["record_id"] == str(record_id)
        assert record["sequence"] == 1
        assert record["kind"] == "tool.result"
        assert record["snippet"] == "用户要求验证低温电解液添加剂配方"
        assert record["truncated"] is False
        assert record["sha256"] == hashlib.sha256(
            "用户要求验证低温电解液添加剂配方".encode()
        ).hexdigest()

        long_record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=10,
            content="长" * 5000,
        )
        clipped = await harness.read(
            context, {"record_id": str(long_record), "byte_limit": 1024}
        )
        assert clipped["ok"] is True
        assert clipped["truncated"] is True
        assert clipped["bytes_returned"] < 1024
        assert clipped["record"]["truncated"] is True
        assert len(clipped["record"]["snippet"]) < 5000

        model_request = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=11,
            content="model.request 快照",
            kind="model.request",
            searchable=False,
        )
        incomplete = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=12,
            content="未完成",
            complete=False,
            searchable=False,
        )
        for excluded in (model_request, incomplete, uuid4()):
            missing = await harness.read(context, {"record_id": str(excluded)})
            assert missing["ok"] is False
            assert missing["error"]["code"] == "NOT_FOUND"

        teammate_record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=13,
            content="协作者私有记录",
            actor_kind="teammate",
            actor_id=seed["tm1_actor"],
        )
        teammate_ctx = MemoryTestRuntime.context(
            tenant_id,
            user_id,
            session_id,
            actor_kind="teammate",
            actor_id=seed["tm2_actor"],
            allowed_tools=("memory_read",),
            teammate_id=seed["tm2_id"],
        )
        denied = await harness.read(teammate_ctx, {"record_id": str(teammate_record)})
        assert denied["ok"] is False
        assert denied["error"]["code"] == "PERMISSION_DENIED"

        for bad_args, code in (
            ({}, "INVALID_INPUT"),
            ({"record_id": str(record_id), "start_sequence": 1}, "INVALID_INPUT"),
            ({"record_id": str(record_id), "end_sequence": 2}, "INVALID_INPUT"),
            ({"start_sequence": 3, "end_sequence": 2}, "INVALID_INPUT"),
            ({"record_id": "not-a-uuid"}, "INVALID_INPUT"),
            ({"record_id": str(record_id), "nope": True}, "INVALID_INPUT"),
        ):
            rejected = await harness.read(context, bad_args)
            assert rejected["ok"] is False
            assert rejected["error"]["code"] == code

    async def test_read_window_orders_and_scopes_records(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        tenant_id, user_id, session_id, seed = await self._seed(memory_runtime)
        harness = MemoryHarness(memory_runtime.memory())
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        main_window = await harness.read(
            context,
            {"start_sequence": 1, "end_sequence": 5, "row_limit": 50},
        )
        assert main_window["ok"] is True
        assert [hit["sequence"] for hit in main_window["results"]] == [1, 2, 3]
        assert all(hit["source"] == "raw_record" for hit in main_window["results"])
        assert main_window["row_count"] == 3
        assert main_window["truncated"] is False
        open_ended = await harness.read(context, {"start_sequence": 1, "row_limit": 2})
        assert [hit["sequence"] for hit in open_ended["results"]] == [1, 2]
        assert open_ended["truncated"] is True

        other_tenant, other_user, other_session = await memory_runtime.create_session()
        await memory_runtime.add_record(
            tenant_id=other_tenant,
            user_id=other_user,
            session_id=other_session,
            sequence=1,
            content="其他会话的记录",
        )
        teammate_ctx = MemoryTestRuntime.context(
            tenant_id,
            user_id,
            session_id,
            actor_kind="teammate",
            actor_id=seed["tm1_actor"],
            allowed_tools=("memory_read",),
            teammate_id=seed["tm1_id"],
        )
        teammate_window = await harness.read(
            teammate_ctx,
            {"start_sequence": 1, "end_sequence": 5, "row_limit": 50},
        )
        assert [hit["sequence"] for hit in teammate_window["results"]] == [2]
        assert all(hit["actor_id"] == seed["tm1_actor"] for hit in teammate_window["results"])

        await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=8,
            content="长" * 1000,
        )
        bounded = await harness.read(
            context,
            {"start_sequence": 1, "row_limit": 50, "byte_limit": 1024, "snippet_chars": 1000},
        )
        assert bounded["ok"] is True
        assert bounded["bytes_returned"] <= 1024
        assert bounded["truncated"] is True


class TestMemoryQuery:
    async def _seed(
        self, memory_runtime: MemoryTestRuntime
    ) -> tuple[UUID, UUID, UUID, dict[str, Any]]:
        harness = MemoryHarness(memory_runtime.memory())
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        tm1_id = uuid4()
        tm2_id = uuid4()
        tm1_actor = f"teammate:{tm1_id}"
        main_one = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="主助手原始记录一",
        )
        main_two = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=2,
            content="主助手原始记录二",
        )
        teammate_one = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=3,
            content="协作者一原始记录",
            actor_kind="teammate",
            actor_id=tm1_actor,
        )
        await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=4,
            content="model.request 快照",
            kind="model.request",
            searchable=False,
        )
        await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=5,
            content="未完成记录",
            complete=False,
            searchable=False,
        )
        other_tenant, other_user, other_session = await memory_runtime.create_session()
        await memory_runtime.add_record(
            tenant_id=other_tenant,
            user_id=other_user,
            session_id=other_session,
            sequence=1,
            content="其他会话秘密",
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        writes = [
            {
                "key": "goal/main",
                "kind": "goal",
                "value": "主助手卡片",
                "refs": [str(main_one)],
                "pinned": True,
            },
            {
                "key": "note/old",
                "kind": "note",
                "value": "旧版正文",
                "refs": [str(main_one)],
            },
            {
                "key": "note/old",
                "kind": "note",
                "value": "新版正文",
                "refs": [str(main_two)],
            },
            {
                "key": "note/secret",
                "kind": "note",
                "value": "待遗忘正文",
                "refs": [str(main_two)],
            },
        ]
        for args in writes:
            written = await harness.write(context, args)
            assert written["ok"] is True
        forgotten = await harness.forget(context, {"key": "note/secret"})
        assert forgotten["ok"] is True
        teammate_ctx = MemoryTestRuntime.context(
            tenant_id,
            user_id,
            session_id,
            actor_kind="teammate",
            actor_id=tm1_actor,
            allowed_tools=("memory_query", "memory_write"),
            teammate_id=tm1_id,
        )
        teammate_card = await harness.write(
            teammate_ctx,
            {
                "key": "note/tm1",
                "kind": "note",
                "value": "协作者卡片正文",
                "refs": [str(teammate_one)],
            },
        )
        assert teammate_card["ok"] is True
        return tenant_id, user_id, session_id, {
            "harness": harness,
            "tm1_id": tm1_id,
            "tm2_id": tm2_id,
            "tm1_actor": tm1_actor,
            "tm1_ctx": teammate_ctx,
            "tm2_ctx": MemoryTestRuntime.context(
                tenant_id,
                user_id,
                session_id,
                actor_kind="teammate",
                actor_id=f"teammate:{tm2_id}",
                allowed_tools=("memory_query",),
                teammate_id=tm2_id,
            ),
        }

    async def test_query_canonical_archive_scopes_session_and_actors(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        tenant_id, user_id, session_id, seed = await self._seed(memory_runtime)
        harness = seed["harness"]
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        main_result = await harness.query(
            context,
            {
                "sql": "SELECT sequence, kind, actor_kind, actor_id, provenance "
                "FROM canonical_archive ORDER BY sequence"
            },
        )
        assert main_result["ok"] is True
        assert main_result["session_id"] == str(session_id)
        assert main_result["columns"] == [
            "sequence",
            "kind",
            "actor_kind",
            "actor_id",
            "provenance",
        ]
        assert main_result["provenance"] == "sql_view"
        assert main_result["untrusted"] is True
        assert main_result["row_count"] == 3
        assert main_result["truncated"] is False
        assert main_result["rows"] == [
            {
                "sequence": 1,
                "kind": "tool.result",
                "actor_kind": "main_assistant",
                "actor_id": "main",
                "provenance": "raw_fact",
            },
            {
                "sequence": 2,
                "kind": "tool.result",
                "actor_kind": "main_assistant",
                "actor_id": "main",
                "provenance": "raw_fact",
            },
            {
                "sequence": 3,
                "kind": "tool.result",
                "actor_kind": "teammate",
                "actor_id": seed["tm1_actor"],
                "provenance": "raw_fact",
            },
        ]
        content = await harness.query(
            context,
            {
                "sql": "SELECT content_text FROM canonical_archive "
                "WHERE sequence = 1"
            },
        )
        assert content["rows"] == [{"content_text": "主助手原始记录一"}]

        tm1_result = await harness.query(
            seed["tm1_ctx"],
            {"sql": "SELECT sequence, actor_id FROM canonical_archive ORDER BY sequence"},
        )
        assert tm1_result["ok"] is True
        assert tm1_result["rows"] == [
            {"sequence": 3, "actor_id": seed["tm1_actor"]}
        ]
        tm2_result = await harness.query(
            seed["tm2_ctx"],
            {"sql": "SELECT sequence FROM canonical_archive ORDER BY sequence"},
        )
        assert tm2_result["ok"] is True
        assert tm2_result["rows"] == []

    async def test_query_cards_and_history_scoping_and_tombstone_masking(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        tenant_id, user_id, session_id, seed = await self._seed(memory_runtime)
        harness = seed["harness"]
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        active = await harness.query(
            context,
            {"sql": "SELECT key, version, value, pinned FROM memory_card ORDER BY key"},
        )
        assert active["ok"] is True
        assert active["rows"] == [
            {
                "key": "goal/main",
                "version": 1,
                "value": "主助手卡片",
                "pinned": True,
            },
            {
                "key": "note/old",
                "version": 2,
                "value": "新版正文",
                "pinned": False,
            },
            {
                "key": "note/tm1",
                "version": 1,
                "value": "协作者卡片正文",
                "pinned": False,
            },
        ]
        pinned = await harness.query(
            context,
            {"sql": "SELECT key FROM memory_card WHERE pinned = true ORDER BY key"},
        )
        assert pinned["rows"] == [{"key": "goal/main"}]
        history = await harness.query(
            context,
            {
                "sql": "SELECT key, version, state, value, superseded_by "
                "FROM memory_card_history "
                "WHERE key IN ('note/old', 'note/secret') ORDER BY key, version"
            },
        )
        assert history["ok"] is True
        assert [
            (row["key"], row["version"], row["state"], row["value"])
            for row in history["rows"]
        ] == [
            ("note/old", 1, "superseded", "旧版正文"),
            ("note/old", 2, "active", "新版正文"),
            ("note/secret", 1, "superseded", None),
            ("note/secret", 2, "tombstoned", None),
        ]
        assert history["rows"][0]["superseded_by"] is not None
        aggregate = await harness.query(
            context,
            {
                "sql": "SELECT kind, COUNT(*) AS n FROM memory_card "
                "GROUP BY kind ORDER BY kind"
            },
        )
        assert aggregate["ok"] is True
        assert aggregate["rows"] == [
            {"kind": "goal", "n": 1},
            {"kind": "note", "n": 2},
        ]

        tm1_active = await harness.query(
            seed["tm1_ctx"],
            {"sql": "SELECT key, value FROM memory_card ORDER BY key"},
        )
        assert tm1_active["ok"] is True
        assert tm1_active["rows"] == [
            {"key": "note/tm1", "value": "协作者卡片正文"}
        ]
        tm1_history = await harness.query(
            seed["tm1_ctx"],
            {"sql": "SELECT key, version FROM memory_card_history ORDER BY version"},
        )
        assert tm1_history["rows"] == [{"key": "note/tm1", "version": 1}]
        tm2_active = await harness.query(
            seed["tm2_ctx"],
            {"sql": "SELECT key FROM memory_card ORDER BY key"},
        )
        assert tm2_active["ok"] is True
        assert tm2_active["rows"] == []

    async def test_query_row_and_byte_limits(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        tenant_id, user_id, session_id, seed = await self._seed(memory_runtime)
        harness = seed["harness"]
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        for offset in range(5):
            await memory_runtime.add_record(
                tenant_id=tenant_id,
                user_id=user_id,
                session_id=session_id,
                sequence=100 + offset,
                content=f"批量长记录{offset}" + "长" * 400,
            )
        limited = await harness.query(
            context,
            {
                "sql": "SELECT sequence FROM canonical_archive "
                "WHERE sequence >= 100 ORDER BY sequence",
                "row_limit": 2,
            },
        )
        assert limited["ok"] is True
        assert [row["sequence"] for row in limited["rows"]] == [100, 101]
        assert limited["row_count"] == 2
        assert limited["truncated"] is True

        huge = await harness.query(
            context,
            {
                "sql": "SELECT content_text FROM canonical_archive WHERE sequence = 100",
                "byte_limit": 1024,
            },
        )
        assert huge["ok"] is True
        assert huge["rows"] == []
        assert huge["row_count"] == 0
        assert huge["bytes_returned"] == 0
        assert huge["truncated"] is True

        for bad_args in (
            {"sql": "SELECT sequence FROM canonical_archive", "row_limit": 0},
            {"sql": "SELECT sequence FROM canonical_archive", "row_limit": 501},
            {"sql": "SELECT sequence FROM canonical_archive", "byte_limit": 100},
            {"sql": "SELECT sequence FROM canonical_archive", "timeout_ms": 0},
            {"sql": "SELECT sequence FROM canonical_archive", "timeout_ms": 99999},
            {"sql": "SELECT sequence FROM canonical_archive", "extra": True},
            {"sql": ""},
        ):
            rejected = await harness.query(context, bad_args)
            assert rejected["ok"] is False
            assert rejected["error"]["code"] == "INVALID_INPUT"

    async def test_query_rejects_writes_ddl_multi_statement_and_unlisted_relations(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        tenant_id, user_id, session_id, seed = await self._seed(memory_runtime)
        harness = seed["harness"]
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        rejected_sql = [
            "DELETE FROM memory_card",
            "UPDATE memory_card SET value = 'x'",
            "INSERT INTO memory_card (key) VALUES ('x')",
            "DROP TABLE runtime_memory.memory_card",
            "CREATE TABLE runtime_memory.escape (id int)",
            "SELECT sequence FROM canonical_archive; DELETE FROM memory_card",
            "SELECT * FROM canonical_archive",
            "SELECT record_id FROM canonical_archive "
            "WHERE sequence = 1; SELECT 1",
            "SELECT * FROM session.raw_archive_record",
            "SELECT * FROM runtime_memory.memory_card",
            "WITH x AS (SELECT record_id FROM canonical_archive) SELECT * FROM x",
            "SELECT a.record_id FROM canonical_archive a "
            "JOIN memory_card m ON true",
            "SELECT record_id FROM canonical_archive "
            "WHERE tenant_id = '00000000-0000-0000-0000-000000000000'",
            "SELECT record_id FROM canonical_archive -- comment",
            "SELECT sequence + 1 FROM canonical_archive",
            "SELECT sequence FROM canonical_archive WHERE sequence = "
            "(SELECT 1)",
            "SELECT pg_read_file('/etc/passwd')",
            "SELECT DISTINCT sequence FROM canonical_archive",
            "SELECT sequence FROM canonical_archive WHERE value LIKE '%x%'",
        ]
        for sql in rejected_sql:
            result = await harness.query(context, {"sql": sql})
            assert result["ok"] is False, sql
            assert result["error"]["code"] == "SQL_REJECTED", sql
        active = await harness.query(
            context,
            {"sql": "SELECT key FROM memory_card WHERE key = 'goal/main'"},
        )
        assert active["rows"] == [{"key": "goal/main"}]


class TestMemoryPermissions:
    async def test_teammate_requires_allowed_tool_subset(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        harness = MemoryHarness(memory_runtime.memory())
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="权限测试记录",
        )
        teammate_id = uuid4()
        actor = f"teammate:{teammate_id}"
        base = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "session_id": session_id,
            "actor_kind": "teammate",
            "actor_id": actor,
            "teammate_id": teammate_id,
        }
        no_tools = MemoryTestRuntime.context(**base, allowed_tools=None)
        denied_search = await harness.search(no_tools, {"query": "权限测试"})
        assert denied_search["ok"] is False
        assert denied_search["error"]["code"] == "PERMISSION_DENIED"
        only_search = MemoryTestRuntime.context(
            **base, allowed_tools=("memory_search",)
        )
        allowed = await harness.search(only_search, {"query": "权限测试"})
        assert allowed["ok"] is True
        denied_query = await harness.query(
            only_search, {"sql": "SELECT sequence FROM canonical_archive"}
        )
        assert denied_query["ok"] is False
        assert denied_query["error"]["code"] == "PERMISSION_DENIED"
        denied_read = await harness.read(only_search, {"start_sequence": 1})
        assert denied_read["ok"] is False
        assert denied_read["error"]["code"] == "PERMISSION_DENIED"
        denied_write = await harness.write(
            only_search,
            {
                "key": "note/x",
                "kind": "note",
                "value": "x",
                "refs": [str(uuid4())],
            },
        )
        assert denied_write["ok"] is False
        assert denied_write["error"]["code"] == "PERMISSION_DENIED"
        denied_forget = await harness.forget(only_search, {"key": "note/x"})
        assert denied_forget["ok"] is False
        assert denied_forget["error"]["code"] == "PERMISSION_DENIED"

    async def test_main_owner_admin_non_owner_and_role_rules(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        harness = MemoryHarness(memory_runtime.memory())
        tenant_id, owner_id, session_id = await memory_runtime.create_session()
        record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=owner_id,
            session_id=session_id,
            sequence=1,
            content="归属测试记录",
        )
        owner_ctx = MemoryTestRuntime.context(
            tenant_id, owner_id, session_id, role="member"
        )
        owner_search = await harness.search(owner_ctx, {"query": "归属测试"})
        assert owner_search["ok"] is True

        other_user = uuid4()
        non_owner_member = MemoryTestRuntime.context(
            tenant_id, other_user, session_id, role="member"
        )
        denied = await harness.search(non_owner_member, {"query": "归属测试"})
        assert denied["ok"] is False
        assert denied["error"]["code"] == "PERMISSION_DENIED"

        admin = MemoryTestRuntime.context(
            tenant_id, other_user, session_id, role="admin"
        )
        admin_search = await harness.search(admin, {"query": "归属测试"})
        assert admin_search["ok"] is True
        admin_read = await harness.read(admin, {"start_sequence": 1})
        assert admin_read["ok"] is True
        admin_write = await harness.write(
            admin,
            {
                "key": "note/admin",
                "kind": "note",
                "value": "管理员写入",
                "refs": [str(record)],
            },
        )
        assert admin_write["ok"] is False
        assert admin_write["error"]["code"] == "PERMISSION_DENIED"

        admin_forget = await harness.forget(admin, {"key": "note/admin"})
        assert admin_forget["ok"] is False
        assert admin_forget["error"]["code"] == "PERMISSION_DENIED"

        viewer = MemoryTestRuntime.context(
            tenant_id, owner_id, session_id, role="viewer"
        )
        viewer_search = await harness.search(viewer, {"query": "归属测试"})
        assert viewer_search["ok"] is True
        viewer_read = await harness.read(viewer, {"start_sequence": 1})
        assert viewer_read["ok"] is True
        viewer_query = await harness.query(
            viewer, {"sql": "SELECT key FROM memory_card"}
        )
        assert viewer_query["ok"] is True
        viewer_write = await harness.write(
            viewer,
            {
                "key": "note/viewer",
                "kind": "note",
                "value": "只读角色写入",
                "refs": [str(record)],
            },
        )
        assert viewer_write["ok"] is False
        assert viewer_write["error"]["code"] == "PERMISSION_DENIED"
        viewer_forget = await harness.forget(viewer, {"key": "note/viewer"})
        assert viewer_forget["ok"] is False
        assert viewer_forget["error"]["code"] == "PERMISSION_DENIED"

        non_owner_viewer = MemoryTestRuntime.context(
            tenant_id, other_user, session_id, role="viewer"
        )
        non_owner_viewer_search = await harness.search(
            non_owner_viewer, {"query": "归属测试"}
        )
        assert non_owner_viewer_search["ok"] is True
        non_owner_viewer_write = await harness.write(
            non_owner_viewer,
            {
                "key": "note/viewer",
                "kind": "note",
                "value": "只读角色写入",
                "refs": [str(record)],
            },
        )
        assert non_owner_viewer_write["ok"] is False
        assert non_owner_viewer_write["error"]["code"] == "PERMISSION_DENIED"

        teammate_id = uuid4()
        teammate = MemoryTestRuntime.context(
            tenant_id,
            other_user,
            session_id,
            actor_kind="teammate",
            actor_id=f"teammate:{teammate_id}",
            teammate_id=teammate_id,
            allowed_tools=("memory_search",),
        )
        wrong_user = await harness.search(teammate, {"query": "归属测试"})
        assert wrong_user["ok"] is False
        assert wrong_user["error"]["code"] == "PERMISSION_DENIED"
        wrong_role = MemoryTestRuntime.context(
            tenant_id,
            owner_id,
            session_id,
            role="viewer",
            actor_kind="teammate",
            actor_id=f"teammate:{teammate_id}",
            teammate_id=teammate_id,
            allowed_tools=("memory_search",),
        )
        wrong_role_result = await harness.search(wrong_role, {"query": "归属测试"})
        assert wrong_role_result["ok"] is False
        assert wrong_role_result["error"]["code"] == "PERMISSION_DENIED"

        invalid_actor = MemoryTestRuntime.context(
            tenant_id,
            owner_id,
            session_id,
            actor_kind="teammate",
            actor_id="teammate:not-a-uuid",
            allowed_tools=("memory_search",),
        )
        invalid_actor_result = await harness.search(
            invalid_actor, {"query": "归属测试"}
        )
        assert invalid_actor_result["ok"] is False
        assert invalid_actor_result["error"]["code"] == "PERMISSION_DENIED"

        missing_session = MemoryTestRuntime.context(
            tenant_id, owner_id, uuid4(), role="member"
        )
        missing_result = await harness.search(missing_session, {"query": "归属测试"})
        assert missing_result["ok"] is False
        assert missing_result["error"]["code"] == "NOT_FOUND"

        other_tenant = uuid4()
        foreign_tenant = MemoryTestRuntime.context(
            other_tenant, owner_id, session_id, role="member"
        )
        foreign_result = await harness.search(foreign_tenant, {"query": "归属测试"})
        assert foreign_result["ok"] is False
        assert foreign_result["error"]["code"] == "NOT_FOUND"

    async def test_write_requires_active_research_task(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        harness = MemoryHarness(memory_runtime.memory())
        tenant_id, user_id, session_id = await memory_runtime.create_session(
            status="archived"
        )
        record = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="归档任务记录",
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        readable = await harness.search(context, {"query": "归档任务"})
        assert readable["ok"] is True
        denied = await harness.write(
            context,
            {
                "key": "note/archived",
                "kind": "note",
                "value": "归档后的写入",
                "refs": [str(record)],
            },
        )
        assert denied["ok"] is False
        assert denied["error"]["code"] == "PERMISSION_DENIED"
        teammate_id = uuid4()
        teammate = MemoryTestRuntime.context(
            tenant_id,
            user_id,
            session_id,
            actor_kind="teammate",
            actor_id=f"teammate:{teammate_id}",
            teammate_id=teammate_id,
            allowed_tools=("memory_write",),
        )
        teammate_write = await harness.write(
            teammate,
            {
                "key": "note/archived",
                "kind": "note",
                "value": "协作者归档写入",
                "refs": [str(record)],
            },
        )
        assert teammate_write["ok"] is False
        assert teammate_write["error"]["code"] == "PERMISSION_DENIED"
