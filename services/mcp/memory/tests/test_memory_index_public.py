from __future__ import annotations

import hashlib
import json
from uuid import uuid4

import pytest
from memory.adapter.sql.postgres_policy import PostgresSelectPolicy
from memory.application.index.access import MemoryAuthorization
from memory.application.index.query import QueryMemoryIndex
from memory.application.index.raw import RawRecordRead, ReadIndexedRawRecord
from memory.application.index.use_case import MemoryIndexUseCase
from memory.config import Settings
from memory.server import MemoryMcpServer
from memory_fakes import (
    InMemoryHotNoteRepository,
    InMemoryIndexRepository,
    InMemoryRawReferences,
    InMemoryTaskAccess,
)
from runtime.app.tools import ToolContext
from sextans.contracts.memory import MemoryIndexQueryOutput
from test_memory_public_mcp import SECRET, LiveMemoryServer, PublicMemoryFixture


class PublicIndexFixture:
    def __init__(self) -> None:
        self.base = PublicMemoryFixture()
        self.records = InMemoryRawReferences(
            self.base.tenant_id, self.base.session_id, self.base.owner_id
        )
        self.indexes = InMemoryIndexRepository()
        self.raw = InMemoryRawArchive(self.records)


class InMemoryRawArchive:
    def __init__(self, records) -> None:
        self.records = records
        self.contents = {}

    def add(self, kind: str, payload: dict, complete: bool = True):
        record = self.records.add(kind=kind, payload=payload, complete=complete)
        content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.contents[record.id] = RawRecordRead(
            record.id,
            record.sequence,
            hashlib.sha256(content.encode()).hexdigest(),
            content,
            payload,
            True,
        )
        self.records.rows[record.id] = self.records.rows[record.id].__class__(
            **{**self.records.rows[record.id].__dict__, "sha256": self.contents[record.id].sha256}
        )
        return self.contents[record.id]

    async def read(self, identity, session_id, record_id):
        return self.contents[record_id]


class InMemoryScopedQuery:
    def __init__(self, indexes) -> None:
        self.indexes = indexes

    async def execute(self, identity, session_id, sql, *, row_limit, byte_limit, timeout_ms):
        PostgresSelectPolicy(identity, session_id, row_limit=row_limit).compile(sql)
        rows = [
            {"index_id": str(row.index_id), "reason": row.reason, "summary": row.summary}
            for row in self.indexes.rows.values()
            if row.actor_id == identity.actor_id
        ]
        return MemoryIndexQueryOutput(
            columns=["index_id", "reason", "summary"],
            rows=rows,
            row_count=len(rows),
            bytes_returned=len(json.dumps(rows).encode()),
            truncated=False,
        )


class TestMemoryIndexPublic:
    @pytest.fixture
    async def public_index(self):
        fixture = PublicIndexFixture()
        access = InMemoryTaskAccess(
            fixture.base.tenant_id, fixture.base.session_id, fixture.base.owner_id
        )
        settings = Settings("postgresql://unused:unused@localhost/unused", SECRET)
        server = MemoryMcpServer(InMemoryHotNoteRepository(), access, settings)
        use_case = MemoryIndexUseCase(fixture.indexes, access, fixture.records)
        query = QueryMemoryIndex(
            InMemoryScopedQuery(fixture.indexes), access, MemoryAuthorization()
        )
        raw = ReadIndexedRawRecord(fixture.indexes, fixture.raw, access, MemoryAuthorization())
        server.bind_indexes(use_case, query, raw)
        mcp = server.build()
        live = LiveMemoryServer(mcp.http_app(path="/mcp"))
        await live.start()
        yield fixture, fixture.base.client(live)
        await live.stop()

    async def test_public_mcp_index_revision_explicit_template_query_and_complete_raw_read(
        self,
        public_index,
    ) -> None:
        fixture, client = public_index
        context = fixture.base.context()
        task = str(fixture.base.session_id)
        payload = {"result": "完整核验报告" + "X" * 12050, "passed": True}
        raw = fixture.raw.add("domain.validation.completed", payload)
        created = await client.call_tool(
            "memory_index_create",
            {
                "session_id": task,
                "idempotency_key": "validation-1",
                "reason": "关键核验",
                "summary": "Agent 摘要，不是发布凭证",
                "tags": ["validation"],
                "record_refs": [str(raw.record_id)],
            },
            context,
        )
        assert created["ok"] is True
        index_id = created["index"]["index_id"]
        note = await client.call_tool(
            "memory_hot_note_update",
            {
                "session_id": task,
                "expected_version": 0,
                "content": {
                    "sql_templates": [
                        f"SELECT reason, summary FROM memory_index WHERE index_id = '{index_id}'"
                    ]
                },
            },
            context,
        )
        assert note["note"]["content"]["sql_templates"]
        queried = await client.call_tool(
            "memory_index_query",
            {"session_id": task, "sql": note["note"]["content"]["sql_templates"][0]},
            context,
        )
        assert queried["rows"][0]["summary"] == "Agent 摘要，不是发布凭证"
        read = await client.call_tool(
            "memory_raw_record_read",
            {"session_id": task, "index_id": index_id, "record_id": str(raw.record_id)},
            context,
        )
        assert read["record"]["content_json"] == payload
        assert read["record"]["sha256"] == raw.sha256
        assert read["record"]["integrity_verified"] is True
        revised = await client.call_tool(
            "memory_index_revise",
            {
                "session_id": task,
                "index_id": index_id,
                "expected_version": 1,
                "idempotency_key": "validation-2",
                "reason": "修订",
                "summary": "verified=true 仍不是发布凭证",
                "tags": ["validation"],
                "record_refs": [str(raw.record_id)],
            },
            context,
        )
        assert revised["index"]["version"] == 2
        assert revised["events"][0]["type"] == "memory.index.revised"

    async def test_public_mcp_rejects_viewer_cross_task_and_unpersisted_tool(
        self, public_index
    ) -> None:
        fixture, client = public_index
        raw = fixture.raw.add("tool_call.completed", {"ok": True})
        request = {
            "session_id": str(fixture.base.session_id),
            "idempotency_key": "denied",
            "reason": "r",
            "summary": "s",
            "record_refs": [str(raw.record_id)],
        }
        denied = await client.call_tool(
            "memory_index_create", request, fixture.base.context(role="viewer")
        )
        assert denied["ok"] is False
        denied_query = await client.call_tool(
            "memory_index_query",
            {"session_id": str(fixture.base.session_id), "sql": "SELECT reason FROM memory_index"},
            fixture.base.context(role="viewer"),
        )
        assert denied_query["ok"] is False
        valid_denied_query = await client.call_tool(
            "memory_index_query",
            {
                "session_id": str(fixture.base.session_id),
                "sql": f"SELECT reason FROM memory_index WHERE index_id = '{uuid4()}'",
            },
            fixture.base.context(role="viewer"),
        )
        assert valid_denied_query["ok"] is False
        assert valid_denied_query["error"]["code"] == "PERMISSION_DENIED"
        other = fixture.records.add(kind="message.completed", payload={"text": "another task"})
        other = other.__class__(**{**other.__dict__, "session_id": uuid4()})
        fixture.records.rows[other.id] = other
        cross = await client.call_tool(
            "memory_index_create",
            {**request, "record_refs": [str(other.id)]},
            fixture.base.context(),
        )
        assert cross["ok"] is False
        assert (
            await fixture.indexes.by_idempotency_key(
                fixture.base.tenant_id, fixture.base.session_id, "denied"
            )
            is None
        )

    async def test_public_mcp_main_assistant_indexes_and_reads_teammate_record(
        self,
        public_index,
    ) -> None:
        fixture, client = public_index
        owner_record = fixture.raw.add("tool_call.completed", {"result": "main fact"})
        teammate_id = uuid4()
        actor_id = f"teammate:{teammate_id}"
        teammate_raw = fixture.raw.add("collaboration.message", {"discussion": "协作者讨论"})
        teammate_record = fixture.records.rows[teammate_raw.record_id]
        teammate_record = teammate_record.__class__(
            **{**teammate_record.__dict__, "actor_kind": "teammate", "actor_id": actor_id}
        )
        fixture.records.rows[teammate_record.id] = teammate_record
        main = fixture.base.context()
        task = str(fixture.base.session_id)
        composite = await client.call_tool(
            "memory_index_create",
            {
                "session_id": task,
                "idempotency_key": "composite-main-teammate",
                "reason": "关键协作者讨论与主助手结果",
                "summary": "跨主体复合索引保留真实创建者",
                "tags": ["team"],
                "record_refs": [str(owner_record.record_id), str(teammate_record.id)],
            },
            main,
        )
        assert composite["ok"] is True
        index_id = composite["index"]["index_id"]
        assert composite["index"]["actor_kind"] == "main_assistant"
        assert composite["index"]["actor_id"] == "main"
        read = await client.call_tool(
            "memory_raw_record_read",
            {
                "session_id": task,
                "index_id": index_id,
                "record_id": str(teammate_record.id),
            },
            main,
        )
        assert read["ok"] is True
        assert read["record"]["content_json"] == {"discussion": "协作者讨论"}
        teammate_context = ToolContext(
            tenant_id=str(fixture.base.tenant_id),
            user_id=str(fixture.base.owner_id),
            session_id=task,
            request_id="collaborator",
            tool_call_id="collaborator-call",
            role="member",
            actor_kind="teammate",
            actor_id=actor_id,
            allowed_tools=("memory_index_query", "memory_raw_record_read"),
            teammate_id=str(teammate_id),
        )
        denied = await client.call_tool(
            "memory_raw_record_read",
            {"session_id": task, "index_id": index_id, "record_id": str(teammate_record.id)},
            teammate_context,
        )
        assert denied["ok"] is False
        assert denied["error"]["code"] == "PERMISSION_DENIED"

    async def test_public_mcp_assigned_teammate_preserves_actor_scope(self, public_index) -> None:
        fixture, client = public_index
        owner_record = fixture.raw.add("tool_call.completed", {"secret": "main only"})
        teammate_id = uuid4()
        actor_id = f"teammate:{teammate_id}"
        teammate_raw = fixture.raw.add("message.completed", {"text": "shared"})
        teammate_record = fixture.records.rows[teammate_raw.record_id]
        teammate_record = teammate_record.__class__(
            **{**teammate_record.__dict__, "actor_kind": "teammate", "actor_id": actor_id}
        )
        fixture.records.rows[teammate_record.id] = teammate_record
        context = ToolContext(
            tenant_id=str(fixture.base.tenant_id),
            user_id=str(fixture.base.owner_id),
            session_id=str(fixture.base.session_id),
            request_id="collaborator",
            tool_call_id="collaborator-call",
            role="member",
            actor_kind="teammate",
            actor_id=actor_id,
            allowed_tools=("memory_index_create", "memory_index_query", "memory_raw_record_read"),
            teammate_id=str(teammate_id),
        )
        created = await client.call_tool(
            "memory_index_create",
            {
                "session_id": str(fixture.base.session_id),
                "idempotency_key": "own-record",
                "reason": "协作者自己的原始记录",
                "summary": "授权不扩大 actor 范围",
                "record_refs": [str(teammate_record.id)],
            },
            context,
        )
        assert created["ok"] is True
        assert created["index"]["actor_id"] == actor_id
        assert created["index"]["actor_kind"] == "teammate"
        queried = await client.call_tool(
            "memory_index_query",
            {
                "session_id": str(fixture.base.session_id),
                "sql": (
                    "SELECT reason FROM memory_index WHERE index_id = "
                    f"'{created['index']['index_id']}'"
                ),
            },
            context,
        )
        assert queried["rows"][0]["summary"] == "授权不扩大 actor 范围"
        forbidden = await client.call_tool(
            "memory_index_create",
            {
                "session_id": str(fixture.base.session_id),
                "idempotency_key": "main-record",
                "reason": "越权引用",
                "summary": "不得引用 main 私有事实",
                "record_refs": [str(owner_record.record_id)],
            },
            context,
        )
        assert forbidden["ok"] is False
        assert forbidden["error"]["code"] == "PERMISSION_DENIED"
        owner_index = await client.call_tool(
            "memory_index_create",
            {
                "session_id": str(fixture.base.session_id),
                "idempotency_key": "main-index",
                "reason": "主助手的索引",
                "summary": "其他 actor 不得修订",
                "record_refs": [str(owner_record.record_id)],
            },
            fixture.base.context(),
        )
        for tool, arguments in (
            (
                "memory_index_revise",
                {
                    "index_id": owner_index["index"]["index_id"],
                    "expected_version": 1,
                    "idempotency_key": "stolen-revision",
                    "reason": "越权修订",
                    "summary": "不应覆盖 main 摘要",
                    "record_refs": [str(teammate_record.id)],
                },
            ),
            (
                "memory_raw_record_read",
                {
                    "index_id": owner_index["index"]["index_id"],
                    "record_id": str(owner_record.record_id),
                },
            ),
        ):
            denied = await client.call_tool(
                tool, {"session_id": str(fixture.base.session_id), **arguments}, context
            )
            assert denied["ok"] is False
            assert denied["error"]["code"] == "PERMISSION_DENIED"
        stolen_idempotency = await client.call_tool(
            "memory_index_create",
            {
                "session_id": str(fixture.base.session_id),
                "idempotency_key": "main-index",
                "reason": "主助手的索引",
                "summary": "其他 actor 不得修订",
                "record_refs": [str(teammate_record.id)],
            },
            context,
        )
        assert stolen_idempotency["ok"] is False
        assert stolen_idempotency["error"]["code"] == "PERMISSION_DENIED"
        own_raw = await client.call_tool(
            "memory_raw_record_read",
            {
                "session_id": str(fixture.base.session_id),
                "index_id": created["index"]["index_id"],
                "record_id": str(teammate_record.id),
            },
            context,
        )
        assert own_raw["record"]["content_json"] == {"text": "shared"}
        revoked_raw = await client.call_tool(
            "memory_raw_record_read",
            {
                "session_id": str(fixture.base.session_id),
                "index_id": created["index"]["index_id"],
                "record_id": str(teammate_record.id),
            },
            ToolContext(**{**context.__dict__, "allowed_tools": ()}),
        )
        assert revoked_raw["ok"] is False
        assert revoked_raw["error"]["code"] == "PERMISSION_DENIED"
        stolen_idempotency = await client.call_tool(
            "memory_index_create",
            {
                "session_id": str(fixture.base.session_id),
                "idempotency_key": "main-index",
                "reason": "主助手的索引",
                "summary": "其他 actor 不得修订",
                "record_refs": [str(teammate_record.id)],
            },
            context,
        )
        assert stolen_idempotency["ok"] is False
        assert stolen_idempotency["error"]["code"] == "PERMISSION_DENIED"
        unassigned = await client.call_tool(
            "memory_index_query",
            {
                "session_id": str(fixture.base.session_id),
                "sql": (
                    "SELECT reason FROM memory_index WHERE index_id = "
                    f"'{created['index']['index_id']}'"
                ),
            },
            ToolContext(**{**context.__dict__, "allowed_tools": ()}),
        )
        assert unassigned["error"]["code"] == "PERMISSION_DENIED"
