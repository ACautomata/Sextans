from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

import psycopg
import pytest
from memory.adapter.db.postgres import PostgresHotNoteRepository, PostgresTaskAccessRepository
from memory.adapter.sql.archive import PostgresArchiveSqlQuery
from memory.adapter.sql.postgres_policy import SqlRejected
from memory.application.archive.model import ArchiveScopePolicy
from memory.application.archive.use_case import QueryCanonicalArchive
from memory.application.hotnote.model import ActorIdentity, HotNoteForbidden, HotNoteNotFound
from memory.application.index.access import MemoryAuthorization
from memory.application.index.model import MemoryIndexForbidden
from psycopg import sql
from psycopg.rows import dict_row
from sextans.contracts.memory import ArchiveSqlQueryInput
from test_memory_infrastructure import (
    MemoryDatabase,
    memory_database,  # noqa: F401
)


@dataclass(frozen=True)
class SqlArchiveSeed:
    other_session_id: UUID
    other_tenant_id: UUID
    other_owner_id: UUID
    other_tenant_session_id: UUID
    main_record_id: UUID
    user_actor_record_id: UUID
    snapshot_id: UUID
    teammate_a_record_id: UUID
    teammate_b_record_id: UUID
    pending_record_id: UUID
    teammate_a_id: UUID
    teammate_b_id: UUID

    @property
    def teammate_a_actor_id(self) -> str:
        return f"teammate:{self.teammate_a_id}"

    @property
    def teammate_b_actor_id(self) -> str:
        return f"teammate:{self.teammate_b_id}"


class TestMemoryArchiveSqlPostgres:
    @pytest.fixture
    async def sql_seed(self, memory_database: MemoryDatabase):  # noqa: F811
        db = memory_database
        other_session = uuid4()
        other_tenant = uuid4()
        other_owner = uuid4()
        other_tenant_session = uuid4()
        teammate_a_id, teammate_b_id = uuid4(), uuid4()
        with psycopg.connect(db.dsn(), autocommit=True) as conn:
            conn.execute("INSERT INTO identity.tenant VALUES (%s,'tenant-b')", (other_tenant,))
            conn.execute(
                "INSERT INTO identity.user VALUES (%s,%s,'member',true)",
                (other_owner, other_tenant),
            )
            conn.execute(
                "INSERT INTO session.session VALUES (%s,%s,%s,'research_task','active')",
                (other_session, db.tenant_id, db.owner_id),
            )
            conn.execute(
                "INSERT INTO session.session VALUES (%s,%s,%s,'research_task','active')",
                (other_tenant_session, other_tenant, other_owner),
            )
        seed = SqlArchiveSeed(
            other_session_id=other_session,
            other_tenant_id=other_tenant,
            other_owner_id=other_owner,
            other_tenant_session_id=other_tenant_session,
            main_record_id=uuid4(),
            user_actor_record_id=uuid4(),
            snapshot_id=uuid4(),
            teammate_a_record_id=uuid4(),
            teammate_b_record_id=uuid4(),
            pending_record_id=uuid4(),
            teammate_a_id=teammate_a_id,
            teammate_b_id=teammate_b_id,
        )
        self._insert_pair(
            db, seed.main_record_id, db.session_id, db.tenant_id, db.owner_id, 20,
            "main_assistant", "main", "tool.result", "低温电解液离子电导率达到12.5毫西门子",
        )
        self._insert_pair(
            db, seed.user_actor_record_id, db.session_id, db.tenant_id, db.owner_id, 21,
            "user", "user-actor", "message.completed", "用户消息正文不进 SQL 视图",
        )
        self._insert_pair(
            db, seed.snapshot_id, db.session_id, db.tenant_id, db.owner_id, 22,
            "main_assistant", "main", "model.request", "model.request 快照大JSON污染内容",
            skip_entry=True,
        )
        self._insert_pair(
            db, seed.teammate_a_record_id, db.session_id, db.tenant_id, db.owner_id, 23,
            "teammate", seed.teammate_a_actor_id, "tool.result", "协作者甲的掺杂实验数据" * 40,
            actor_id_override=seed.teammate_a_actor_id,
        )
        self._insert_pair(
            db, seed.teammate_b_record_id, db.session_id, db.tenant_id, db.owner_id, 24,
            "teammate", seed.teammate_b_actor_id, "tool.result", "协作者乙的隔膜实验数据" * 40,
            actor_id_override=seed.teammate_b_actor_id,
        )
        self._insert_pair(
            db, seed.pending_record_id, db.session_id, db.tenant_id, db.owner_id, 25,
            "main_assistant", "main", "tool.result", "尚未完成归档的半成品对象", complete=False,
        )
        self._insert_pair(
            db, uuid4(), other_session, db.tenant_id, db.owner_id, 20,
            "main_assistant", "main", "tool.result", "同租户另一会话的私有结果",
        )
        self._insert_pair(
            db, uuid4(), other_tenant_session, other_tenant, other_owner, 20,
            "main_assistant", "main", "tool.result", "另一租户机密实验数据",
        )
        return db, seed

    def _insert_pair(
        self,
        db: MemoryDatabase,
        record_id: UUID,
        session_id: UUID,
        tenant_id: UUID,
        user_id: UUID,
        sequence: int,
        actor_kind: str,
        actor_id: str,
        kind: str,
        content: str,
        *,
        complete: bool = True,
        skip_entry: bool = False,
        actor_id_override: str | None = None,
    ) -> None:
        del actor_id_override
        with psycopg.connect(db.dsn(), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO session.raw_archive_record ("
                "id,tenant_id,session_id,user_id,run_id,sequence,actor_kind,actor_id,role,"
                "kind,sha256,complete,completed_at) "
                "VALUES (%s,%s,%s,%s,'run-sql',%s,%s,%s,'member',%s,%s,%s,"
                "CASE WHEN %s THEN now() ELSE NULL END)",
                (
                    record_id, tenant_id, session_id, user_id, sequence, actor_kind,
                    actor_id, kind, "c" * 64, complete, complete,
                ),
            )
            if skip_entry:
                return
            conn.execute(
                "INSERT INTO session.raw_archive_search_entry ("
                "record_id,tenant_id,user_id,session_id,actor_kind,actor_id,role,kind,"
                "sequence,content_text,tsv_bigram,sha256,byte_length,created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,'member',%s,%s,%s,"
                "to_tsvector('simple',%s),%s,%s,now())",
                (
                    record_id, tenant_id, user_id, session_id, actor_kind, actor_id, kind,
                    sequence, content, content, "c" * 64, len(content.encode("utf-8")),
                ),
            )

    def main_identity(self, db: MemoryDatabase) -> ActorIdentity:
        return ActorIdentity(
            tenant_id=db.tenant_id,
            user_id=db.owner_id,
            session_id=db.session_id,
            role="member",
            actor_kind="main_assistant",
            actor_id="main",
        )

    def teammate_a_identity(
        self, db: MemoryDatabase, seed: SqlArchiveSeed, tools: frozenset[str] | None = None
    ) -> ActorIdentity:
        return ActorIdentity(
            tenant_id=db.tenant_id,
            user_id=db.owner_id,
            session_id=db.session_id,
            role="member",
            actor_kind="teammate",
            actor_id=seed.teammate_a_actor_id,
            allowed_tools=tools if tools is not None else frozenset({"memory_archive_query"}),
            teammate_id=seed.teammate_a_id,
        )

    async def service(
        self, db: MemoryDatabase
    ) -> tuple[QueryCanonicalArchive, PostgresHotNoteRepository]:
        repo = await PostgresHotNoteRepository.connect(
            db.dsn(role=db.role) + " options='-c search_path=mcp_memory'"
        )
        service = QueryCanonicalArchive(
            PostgresArchiveSqlQuery(repo, db.read_role),
            PostgresTaskAccessRepository(repo),
            ArchiveScopePolicy(MemoryAuthorization()),
        )
        return service, repo

    async def test_view_is_security_barrier_and_read_role_has_no_base_table_grants(
        self, sql_seed
    ) -> None:
        db, _ = sql_seed
        with psycopg.connect(db.dsn(), row_factory=dict_row) as conn:
            view = conn.execute(
                "SELECT reloptions, pg_get_userbyid(relowner) AS owner FROM pg_class "
                "WHERE oid = 'mcp_memory.raw_archive_canonical_scoped'::regclass"
            ).fetchone()
            assert view is not None and "security_barrier=true" in (view["reloptions"] or [])
            conn.execute("BEGIN")
            conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(db.read_role)))
            for table in (
                "session.raw_archive_record",
                "session.raw_archive_search_entry",
                "mcp_memory.memory_index_revision",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(f"SELECT * FROM {table} LIMIT 1")
                conn.rollback()
                conn.execute("BEGIN")
                conn.execute(
                    sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(db.read_role))
                )
            for key, value in (
                ("sextans.tenant_id", str(db.tenant_id)),
                ("sextans.session_id", str(db.session_id)),
                ("sextans.user_id", str(db.owner_id)),
                ("sextans.role", "member"),
                ("sextans.actor_kind", "main_assistant"),
                ("sextans.actor_id", "main"),
            ):
                conn.execute("SELECT set_config(%s,%s,true)", (key, value))
            rows = conn.execute(
                "SELECT sequence FROM mcp_memory.raw_archive_canonical_scoped ORDER BY sequence"
            ).fetchall()
            assert [row["sequence"] for row in rows] == [20, 23, 24]
            conn.rollback()

    async def test_main_canonical_query_excludes_snapshots_pending_and_outside_scope(
        self, sql_seed
    ) -> None:
        db, seed = sql_seed
        service, repo = await self.service(db)
        try:
            result = await service.execute(
                self.main_identity(db),
                ArchiveSqlQueryInput(
                    session_id=db.session_id,
                    sql="SELECT record_id, sequence, kind, run_id, provenance "
                    "FROM canonical_archive ORDER BY sequence ASC",
                ),
            )
            assert result.ok is True
            assert result.provenance == "raw_fact" and result.untrusted is True
            assert result.session_id == db.session_id
            assert [row["sequence"] for row in result.rows] == [20, 23, 24]
            assert result.truncated is False and result.row_count == 3
            assert all(row["provenance"] == "raw_fact" for row in result.rows)
            assert "object_key" not in result.columns and "tenant_id" not in result.columns

            filtered = await service.execute(
                self.main_identity(db),
                ArchiveSqlQueryInput(
                    session_id=db.session_id,
                    sql="SELECT sequence, content_text FROM canonical_archive "
                    "WHERE kind = 'tool.result' AND content_text ILIKE '%电导率%' "
                    "AND sequence >= 10 ORDER BY sequence DESC",
                ),
            )
            assert [row["sequence"] for row in filtered.rows] == [20]
            assert "12.5" in filtered.rows[0]["content_text"]

            raw_table_bypass = "SELECT id FROM session.raw_archive_record"
            with pytest.raises(SqlRejected):
                await service.execute(
                    self.main_identity(db),
                    ArchiveSqlQueryInput(session_id=db.session_id, sql=raw_table_bypass),
                )
            assert seed.snapshot_id is not None
        finally:
            await repo.close()

    async def test_teammate_actor_scope_and_tool_capability_enforced(self, sql_seed) -> None:
        db, seed = sql_seed
        service, repo = await self.service(db)
        try:
            own = await service.execute(
                self.teammate_a_identity(db, seed),
                ArchiveSqlQueryInput(
                    session_id=db.session_id,
                    sql="SELECT sequence, actor_id FROM canonical_archive ORDER BY sequence",
                ),
            )
            assert [row["sequence"] for row in own.rows] == [23]
            assert own.rows[0]["actor_id"] == seed.teammate_a_actor_id

            for tools in (
                frozenset({"memory_index_query"}),
                frozenset({"memory_archive_search"}),
                frozenset(),
            ):
                identity = self.teammate_a_identity(db, seed, tools)
                with pytest.raises(MemoryIndexForbidden):
                    await service.execute(
                        identity,
                        ArchiveSqlQueryInput(
                            session_id=db.session_id,
                            sql="SELECT sequence FROM canonical_archive",
                        ),
                    )

            spoofed = ActorIdentity(
                db.tenant_id, db.owner_id, db.session_id, "member",
                actor_kind="teammate", actor_id=f"teammate:{uuid4()}",
                teammate_id=seed.teammate_a_id,
                allowed_tools=frozenset({"memory_archive_query"}),
            )
            with pytest.raises(MemoryIndexForbidden):
                await service.execute(
                    spoofed,
                    ArchiveSqlQueryInput(
                        session_id=db.session_id,
                        sql="SELECT sequence FROM canonical_archive",
                    ),
                )

            viewer = ActorIdentity(db.tenant_id, db.owner_id, db.session_id, "viewer")
            with pytest.raises(MemoryIndexForbidden):
                await service.execute(
                    viewer,
                    ArchiveSqlQueryInput(
                        session_id=db.session_id,
                        sql="SELECT sequence FROM canonical_archive",
                    ),
                )
        finally:
            await repo.close()

    async def test_cross_session_and_cross_tenant_requests_rejected(self, sql_seed) -> None:
        db, seed = sql_seed
        service, repo = await self.service(db)
        try:
            with pytest.raises(MemoryIndexForbidden):
                await service.execute(
                    self.main_identity(db),
                    ArchiveSqlQueryInput(
                        session_id=seed.other_session_id,
                        sql="SELECT sequence FROM canonical_archive",
                    ),
                )
            with pytest.raises((HotNoteForbidden, HotNoteNotFound, MemoryIndexForbidden)):
                await service.execute(
                    self.main_identity(db),
                    ArchiveSqlQueryInput(
                        session_id=seed.other_tenant_session_id,
                        sql="SELECT sequence FROM canonical_archive",
                    ),
                )
        finally:
            await repo.close()

    async def test_row_and_byte_limits_and_truncation_markers(self, sql_seed) -> None:
        db, _ = sql_seed
        service, repo = await self.service(db)
        try:
            main_identity = self.main_identity(db)
            limited = await service.execute(
                main_identity,
                ArchiveSqlQueryInput(
                    session_id=db.session_id,
                    sql="SELECT sequence FROM canonical_archive ORDER BY sequence",
                    row_limit=2,
                ),
            )
            assert limited.row_count == 2 and len(limited.rows) == 2
            assert limited.truncated is True and limited.untrusted is True

            exact = await service.execute(
                main_identity,
                ArchiveSqlQueryInput(
                    session_id=db.session_id,
                    sql="SELECT sequence FROM canonical_archive WHERE sequence = 20",
                    row_limit=1,
                ),
            )
            assert exact.row_count == 1 and exact.truncated is False

            clamped = await service.execute(
                main_identity,
                ArchiveSqlQueryInput(
                    session_id=db.session_id,
                    sql="SELECT sequence FROM canonical_archive ORDER BY sequence LIMIT 5000",
                    row_limit=2,
                ),
            )
            assert clamped.row_count == 2 and clamped.truncated is True

            byte_limited = await service.execute(
                main_identity,
                ArchiveSqlQueryInput(
                    session_id=db.session_id,
                    sql="SELECT sequence, content_text FROM canonical_archive ORDER BY sequence",
                    byte_limit=1024,
                ),
            )
            assert byte_limited.bytes_returned <= 1024 and byte_limited.truncated is True
        finally:
            await repo.close()

    async def test_statement_timeout_and_read_only_transaction(self, sql_seed) -> None:
        db, _ = sql_seed
        with psycopg.connect(db.dsn(), autocommit=True) as conn:
            conn.execute(
                """INSERT INTO session.raw_archive_record (
                    id,tenant_id,session_id,user_id,run_id,sequence,actor_kind,actor_id,
                    role,kind,sha256,complete,completed_at
                ) SELECT gen_random_uuid(), %s, %s, %s, 'run-load', s, 'main_assistant', 'main',
                    'member', 'tool.result', repeat('c', 64), true, now()
                  FROM generate_series(10000, 30000) AS s""",
                (db.tenant_id, db.session_id, db.owner_id),
            )
            conn.execute(
                """INSERT INTO session.raw_archive_search_entry (
                    record_id,tenant_id,user_id,session_id,actor_kind,actor_id,role,kind,
                    sequence,content_text,tsv_bigram,sha256,byte_length,created_at
                ) SELECT r.id, r.tenant_id, r.user_id, r.session_id, r.actor_kind, r.actor_id,
                    'member', r.kind, r.sequence, repeat('slow-payload-', 40) || r.sequence::text,
                    to_tsvector('simple', 'payload'), r.sha256, 1200, now()
                  FROM session.raw_archive_record r WHERE r.sequence BETWEEN 10000 AND 30000"""
            )
        service, repo = await self.service(db)
        try:
            with pytest.raises(TimeoutError):
                await service.execute(
                    self.main_identity(db),
                    ArchiveSqlQueryInput(
                        session_id=db.session_id,
                        sql="SELECT record_id, content_text FROM canonical_archive "
                        "WHERE content_text ILIKE '%never-hits-anywhere%' ORDER BY content_text",
                        timeout_ms=1,
                        row_limit=500,
                    ),
                )
            after = await service.execute(
                self.main_identity(db),
                ArchiveSqlQueryInput(
                    session_id=db.session_id,
                    sql="SELECT sequence FROM canonical_archive WHERE sequence = 20",
                ),
            )
            assert after.rows == [{"sequence": 20}]
        finally:
            await repo.close()

        with psycopg.connect(db.dsn(), autocommit=False) as conn:
            conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(db.read_role)))
            conn.execute("SET LOCAL transaction_read_only = on")
            mode = conn.execute("SELECT current_setting('transaction_read_only')").fetchone()[0]
            assert mode == "on"
            with pytest.raises(
                (psycopg.errors.ReadOnlySqlTransaction, psycopg.errors.InsufficientPrivilege)
            ):
                conn.execute(
                    "UPDATE session.raw_archive_record SET kind='forged' WHERE sequence=20"
                )
            conn.rollback()

    async def test_admin_reads_other_user_task_rows_by_task_owner_scope(self, sql_seed) -> None:
        db, _ = sql_seed
        service, repo = await self.service(db)
        try:
            admin_user_id = uuid4()
            with psycopg.connect(db.dsn(), autocommit=True) as conn:
                conn.execute(
                    "INSERT INTO identity.user VALUES (%s,%s,'admin',true)",
                    (admin_user_id, db.tenant_id),
                )
            admin = ActorIdentity(
                tenant_id=db.tenant_id,
                user_id=admin_user_id,
                session_id=db.session_id,
                role="admin",
                actor_kind="main_assistant",
                actor_id="main",
            )
            result = await service.execute(
                admin,
                ArchiveSqlQueryInput(
                    session_id=db.session_id,
                    sql="SELECT sequence FROM canonical_archive ORDER BY sequence",
                ),
            )
            assert [row["sequence"] for row in result.rows] == [20, 23, 24]
            assert result.untrusted is True and result.provenance == "raw_fact"
        finally:
            await repo.close()


class TestArchiveSqlAggregateExecution:
    async def test_count_and_group_by_execute_scoped_on_read_only_role(
        self, memory_database: MemoryDatabase  # noqa: F811
    ) -> None:
        db = memory_database
        harness = TestMemoryArchiveSqlPostgres()

        for seq, kind, actor_kind, actor_id in (
            (9101, "tool.result", "main_assistant", "main"),
            (9102, "tool.result", "main_assistant", "main"),
            (9103, "model.response", "main_assistant", "main"),
        ):
            harness._insert_pair(
                db, uuid4(), db.session_id, db.tenant_id, db.owner_id, seq,
                actor_kind, actor_id, kind, f"聚合探针内容 {seq}",
            )
        harness._insert_pair(
            db, uuid4(), db.session_id, db.tenant_id, db.owner_id, 9104,
            "main_assistant", "main", "tool.result", "未完成记录不得计入", complete=False,
        )

        service, repo = await harness.service(db)
        try:
            identity = harness.main_identity(db)
            grouped = await service.execute(
                identity,
                ArchiveSqlQueryInput(
                    session_id=db.session_id,
                    sql="SELECT kind, COUNT(*) AS cnt FROM canonical_archive "
                    "GROUP BY kind ORDER BY cnt DESC, kind ASC",
                ),
            )
            counts = {row["kind"]: row["cnt"] for row in grouped.rows}
            assert counts.get("tool.result") == 2
            assert counts.get("model.response") == 1
            assert "message.completed" not in counts

            total = await service.execute(
                identity,
                ArchiveSqlQueryInput(
                    session_id=db.session_id, sql="SELECT COUNT(*) FROM canonical_archive"
                ),
            )
            assert total.row_count == 1
            assert sum(row["cnt"] for row in grouped.rows) == total.rows[0]["count"]

            by_column = await service.execute(
                identity,
                ArchiveSqlQueryInput(
                    session_id=db.session_id,
                    sql="SELECT COUNT(sequence) AS n FROM canonical_archive",
                ),
            )
            assert by_column.rows[0]["n"] == total.rows[0]["count"]

            for bad_sql in (
                "SELECT COUNT(DISTINCT kind) FROM canonical_archive",
                "SELECT kind, COUNT(*) FROM canonical_archive GROUP BY kind HAVING COUNT(*) > 1",
            ):
                with pytest.raises(SqlRejected):
                    await service.execute(
                        identity,
                        ArchiveSqlQueryInput(session_id=db.session_id, sql=bad_sql),
                    )
        finally:
            await repo.close()
