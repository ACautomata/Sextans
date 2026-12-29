from __future__ import annotations

from uuid import UUID, uuid4

import psycopg
import pytest
from memory.adapter.db.postgres import PostgresHotNoteRepository, PostgresTaskAccessRepository
from memory.adapter.sql.archive import PostgresArchiveSqlQuery
from memory.application.archive.model import ArchiveScopePolicy
from memory.application.archive.use_case import QueryCanonicalArchive
from memory.application.index.access import MemoryAuthorization
from memory.config import Settings
from memory.main import MemoryApplication
from memory.server import MemoryMcpServer
from psycopg import sql
from runtime.app.mcp.client import McpServerConfig, McpToolClient
from runtime.app.tools import ToolContext
from sextans.contracts.memory import ArchiveSqlQueryOutput
from test_memory_infrastructure import (
    MemoryDatabase,
    memory_database,  # noqa: F401
)
from test_memory_public_mcp import SECRET, LiveMemoryServer


class TimeoutSqlAdapter:
    async def execute(self, *args, **kwargs) -> ArchiveSqlQueryOutput:
        raise TimeoutError("simulated statement timeout")


class ArchiveSqlSeeder:
    def insert_record(
        self,
        db: MemoryDatabase,
        sequence: int,
        kind: str,
        content: str,
        *,
        session_id: UUID | None = None,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
    ) -> UUID:
        record_id = uuid4()
        session_id = session_id or db.session_id
        with psycopg.connect(db.dsn(), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO session.raw_archive_record ("
                "id,tenant_id,session_id,user_id,run_id,sequence,actor_kind,actor_id,role,"
                "kind,sha256,complete,completed_at) "
                "VALUES (%s,%s,%s,%s,'run-mcp',%s,%s,%s,'member',%s,%s,true,now())",
                (
                    record_id, db.tenant_id, session_id, db.owner_id, sequence, actor_kind,
                    actor_id, kind, "d" * 64,
                ),
            )
            if kind != "model.request":
                conn.execute(
                    "INSERT INTO session.raw_archive_search_entry ("
                    "record_id,tenant_id,user_id,session_id,actor_kind,actor_id,role,kind,"
                    "sequence,content_text,tsv_bigram,sha256,byte_length,created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,'member',%s,%s,%s,"
                    "to_tsvector('simple',%s),%s,%s,now())",
                    (
                        record_id, db.tenant_id, db.owner_id, session_id, actor_kind,
                        actor_id, kind, sequence, content, content, "d" * 64,
                        len(content.encode("utf-8")),
                    ),
                )
        return record_id


class TestMemoryArchiveSqlPublic:
    @pytest.fixture
    def mcp_database(self, memory_database: MemoryDatabase):  # noqa: F811
        db = memory_database
        with psycopg.connect(db.dsn(), autocommit=True) as conn:
            conn.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE "
                "rolname = 'mcp_memory_read') THEN CREATE ROLE mcp_memory_read NOLOGIN; "
                "END IF; END $$"
            )
            conn.execute(
                sql.SQL("GRANT mcp_memory_read TO {} WITH INHERIT FALSE").format(
                    sql.Identifier(db.role)
                )
            )
            conn.execute("GRANT USAGE ON SCHEMA mcp_memory TO mcp_memory_read")
            conn.execute(
                "GRANT SELECT ON mcp_memory.raw_archive_canonical_scoped TO mcp_memory_read"
            )
            conn.execute(
                "REVOKE ALL ON session.raw_archive_record, session.raw_archive_search_entry "
                "FROM mcp_memory_read"
            )
            other_session = uuid4()
            conn.execute(
                "INSERT INTO session.session VALUES (%s,%s,%s,'research_task','active')",
                (other_session, db.tenant_id, db.owner_id),
            )
        helper = ArchiveSqlSeeder()
        ids = {
            "main": helper.insert_record(db, 50, "tool.result", "主会话 canonical SQL 证据"),
            "main_second": helper.insert_record(db, 54, "tool.result", "第二条主会话证据"),
            "snapshot": helper.insert_record(db, 51, "model.request", "快照污染内容"),
            "other": helper.insert_record(
                db, 50, "tool.result", "其他会话内容", session_id=other_session
            ),
        }
        return db, other_session, ids

    def context(self, db: MemoryDatabase, **overrides) -> ToolContext:
        values = {
            "tenant_id": str(db.tenant_id),
            "user_id": str(db.owner_id),
            "session_id": str(db.session_id),
            "request_id": "mcp-sql",
            "tool_call_id": "mcp-sql-1",
            "role": "member",
        }
        values.update(overrides)
        return ToolContext(**values)

    def client_for(self, live: LiveMemoryServer) -> McpToolClient:
        return McpToolClient(
            McpServerConfig(
                name="memory",
                url=f"{live.base_url}/mcp",
                scope="mcp:memory",
                timeout_seconds=10,
                max_retries=0,
            ),
            SECRET,
        )

    async def test_memory_application_lifespan_wires_memory_archive_query_end_to_end(
        self, mcp_database
    ) -> None:
        db, other_session, ids = mcp_database
        dsn_url = f"postgresql://{db.role}:{db.role_password}@{db.host}:{db.port}/{db.name}"
        application = MemoryApplication(
            Settings(database_url=dsn_url, internal_jwt_secret=SECRET)
        )
        live = LiveMemoryServer(application.app)
        await live.start()
        client = self.client_for(live)
        try:
            tools = {tool.name for tool in await client.list_tools()}
            assert "memory_archive_query" in tools

            result = await client.call_tool(
                "memory_archive_query",
                {
                    "session_id": str(db.session_id),
                    "sql": "SELECT record_id, sequence, kind FROM canonical_archive "
                    "ORDER BY sequence",
                },
                self.context(db),
            )
            assert result["ok"] is True and result["provenance"] == "raw_fact"
            assert result["untrusted"] is True and result["truncated"] is False
            assert [row["sequence"] for row in result["rows"]] == [50, 54]
            assert ids["snapshot"] not in {row["record_id"] for row in result["rows"]}
            assert str(ids["main"]) in {row["record_id"] for row in result["rows"]}

            capped = await client.call_tool(
                "memory_archive_query",
                {
                    "session_id": str(db.session_id),
                    "sql": "SELECT sequence FROM canonical_archive ORDER BY sequence",
                    "row_limit": 1,
                },
                self.context(db),
            )
            assert capped["ok"] is True and capped["row_count"] == 1
            assert capped["truncated"] is True and capped["untrusted"] is True

            for bad_sql in (
                "DELETE FROM canonical_archive",
                "SELECT pg_read_file('/etc/passwd') FROM canonical_archive",
                "SELECT id FROM session.raw_archive_record",
                "SELECT sequence FROM canonical_archive; SELECT 1",
            ):
                rejected = await client.call_tool(
                    "memory_archive_query",
                    {"session_id": str(db.session_id), "sql": bad_sql},
                    self.context(db),
                )
                assert rejected["ok"] is False
                assert rejected["error"]["code"] == "INVALID_INPUT"

            wrong_session = await client.call_tool(
                "memory_archive_query",
                {
                    "session_id": str(other_session),
                    "sql": "SELECT sequence FROM canonical_archive",
                },
                self.context(db),
            )
            assert wrong_session["ok"] is False
            assert wrong_session["error"]["code"] == "PERMISSION_DENIED"
        finally:
            await live.stop()

    async def test_teammate_mcp_scope_and_timeout_envelope(self, mcp_database) -> None:
        db, _, _ = mcp_database
        tm_uuid = uuid4()
        tm_actor = f"teammate:{tm_uuid}"
        other_tm_actor = f"teammate:{uuid4()}"
        helper = ArchiveSqlSeeder()
        helper.insert_record(
            db, 53, "tool.result", "真正的协作者记录", actor_kind="teammate", actor_id=tm_actor
        )
        helper.insert_record(
            db, 55, "tool.result", "别的协作者记录",
            actor_kind="teammate", actor_id=other_tm_actor,
        )
        repo = await PostgresHotNoteRepository.connect(
            db.dsn(role=db.role) + " options='-c search_path=mcp_memory'"
        )
        service = QueryCanonicalArchive(
            PostgresArchiveSqlQuery(repo, db.read_role),
            PostgresTaskAccessRepository(repo),
            ArchiveScopePolicy(MemoryAuthorization()),
        )
        server = MemoryMcpServer(
            repo, PostgresTaskAccessRepository(repo), Settings("postgresql://unused", SECRET)
        )
        server.bind_archive_query(service)
        live = LiveMemoryServer(server.build().http_app(path="/mcp"))
        await live.start()
        client = self.client_for(live)
        try:
            ok = await client.call_tool(
                "memory_archive_query",
                {
                    "session_id": str(db.session_id),
                    "sql": "SELECT sequence FROM canonical_archive",
                },
                self.context(
                    db, actor_kind="teammate", actor_id=tm_actor,
                    teammate_id=str(tm_uuid), allowed_tools=("memory_archive_query",),
                ),
            )
            assert ok["ok"] is True and [r["sequence"] for r in ok["rows"]] == [53]

            denied = await client.call_tool(
                "memory_archive_query",
                {
                    "session_id": str(db.session_id),
                    "sql": "SELECT sequence FROM canonical_archive",
                },
                self.context(
                    db, actor_kind="teammate", actor_id=tm_actor,
                    teammate_id=str(tm_uuid), allowed_tools=("memory_index_query",),
                ),
            )
            assert denied["ok"] is False and denied["error"]["code"] == "PERMISSION_DENIED"
        finally:
            await live.stop()
            await repo.close()

        timeout_server = MemoryMcpServer(
            object(), object(), Settings("postgresql://unused", SECRET)
        )
        timeout_server.bind_archive_query(TimeoutSqlAdapter())
        timeout_live = LiveMemoryServer(timeout_server.build().http_app(path="/mcp"))
        await timeout_live.start()
        timeout_client = self.client_for(timeout_live)
        try:
            timed_out = await timeout_client.call_tool(
                "memory_archive_query",
                {
                    "session_id": str(db.session_id),
                    "sql": "SELECT sequence FROM canonical_archive",
                },
                self.context(db),
            )
            assert timed_out["ok"] is False and timed_out["error"]["code"] == "TIMEOUT"
        finally:
            await timeout_live.stop()
