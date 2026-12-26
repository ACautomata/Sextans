from __future__ import annotations

import asyncio
from uuid import uuid4

import psycopg
import pytest
from memory.adapter.db.index import PostgresMemoryIndexRepository, PostgresRawReferenceRepository
from memory.adapter.db.postgres import PostgresHotNoteRepository, PostgresTaskAccessRepository
from memory.adapter.sql.postgres import PostgresMemoryQuery
from memory.adapter.sql.postgres_policy import PostgresSelectPolicy, SqlRejected
from memory.application.hotnote.model import ActorIdentity, HotNoteForbidden
from memory.application.index.access import MemoryAuthorization
from memory.application.index.model import MemoryIndexForbidden
from memory.application.index.query import QueryMemoryIndex
from memory.application.index.use_case import MemoryIndexUseCase
from psycopg.rows import dict_row
from sextans.contracts.memory import MemoryIndexCreateInput, MemoryIndexQueryInput
from test_memory_infrastructure import (
    MemoryDatabase,
    memory_database,  # noqa: F401
)


class TestMemoryIndexPostgres:
    @pytest.fixture
    async def real_index(self, memory_database: MemoryDatabase):  # noqa: F811
        repo = await PostgresHotNoteRepository.connect(
            memory_database.dsn(role=memory_database.role)
        )
        access = PostgresTaskAccessRepository(repo)
        identity = ActorIdentity(
            memory_database.tenant_id,
            memory_database.owner_id,
            memory_database.session_id,
            "member",
        )
        records = PostgresRawReferenceRepository(repo)
        use_case = MemoryIndexUseCase(PostgresMemoryIndexRepository(repo), access, records)
        query = QueryMemoryIndex(
            PostgresMemoryQuery(repo, "mcp_memory_read_test"), access, MemoryAuthorization()
        )
        raw = self.conn_rows(memory_database, "SELECT * FROM session.raw_archive_record")[0]
        try:
            yield memory_database, repo, identity, use_case, query, raw
        finally:
            await repo.close()

    def conn_rows(self, database, sql):
        with psycopg.connect(database.dsn(), row_factory=dict_row) as conn:
            return conn.execute(sql).fetchall()

    def input_for(self, identity, row, key="one"):
        return MemoryIndexCreateInput(
            session_id=identity.session_id,
            idempotency_key=key,
            reason="重要核验",
            summary="摘要不是发布凭证",
            tags=["核验"],
            record_refs=[row["id"]],
        )

    async def test_real_postgres_atomic_reference_validation_and_scoped_query(
        self, real_index
    ) -> None:
        db, repo, identity, use_case, query, raw = real_index
        created = await use_case.create(identity, self.input_for(identity, raw))
        assert created.index.record_refs[0].sha256 == "a" * 64
        repeated = await use_case.create(identity, self.input_for(identity, raw))
        assert repeated.events == []
        result = await query.execute(
            identity,
            MemoryIndexQueryInput(
                session_id=identity.session_id,
                sql=(
                    "SELECT reason, summary, record_refs FROM memory_index "
                    f"WHERE index_id = '{created.index.index_id}'"
                ),
            ),
        )
        assert result.rows[0]["summary"] == "摘要不是发布凭证"
        assert "object_key" not in result.columns
        with psycopg.connect(db.dsn()) as conn:
            assert (
                conn.execute("SELECT count(*) FROM mcp_memory.memory_index_revision").fetchone()[0]
                == 1
            )
            assert (
                conn.execute(
                    "SELECT count(*) FROM mcp_memory.memory_event WHERE index_id IS NOT NULL"
                ).fetchone()[0]
                == 1
            )
            assert (
                conn.execute("SELECT sha256 FROM session.raw_archive_record").fetchone()[0]
                == "a" * 64
            )

    async def test_cross_task_reference_atomically_leaves_no_index_or_event(
        self, real_index
    ) -> None:
        db, repo, identity, use_case, _, raw = real_index
        other_task = uuid4()
        with psycopg.connect(db.dsn(), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO session.session VALUES (%s,%s,%s,'research_task','active')",
                (other_task, db.tenant_id, db.owner_id),
            )
            other = dict(raw)
            other["id"], other["session_id"] = uuid4(), other_task
            columns = ",".join(other)
            placeholders = ",".join(["%s"] * len(other))
            conn.execute(
                f"INSERT INTO session.raw_archive_record ({columns}) VALUES ({placeholders})",
                list(other.values()),
            )
        with pytest.raises(MemoryIndexForbidden):
            await use_case.create(identity, self.input_for(identity, other))
        with psycopg.connect(db.dsn()) as conn:
            assert (
                conn.execute("SELECT count(*) FROM mcp_memory.memory_index_revision").fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT count(*) FROM mcp_memory.memory_event WHERE index_id IS NOT NULL"
                ).fetchone()[0]
                == 0
            )

    async def test_read_only_role_blocks_bypass_and_query_scope_hides_other_actor(
        self, real_index
    ) -> None:
        db, repo, identity, use_case, query, raw = real_index
        await use_case.create(identity, self.input_for(identity, raw))
        other_actor = ActorIdentity(db.tenant_id, uuid4(), db.session_id, "member")
        with psycopg.connect(db.dsn(), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO identity.user VALUES (%s,%s,'member',true)",
                (other_actor.user_id, db.tenant_id),
            )
        with pytest.raises((MemoryIndexForbidden, HotNoteForbidden)):
            await query.execute(
                other_actor,
                MemoryIndexQueryInput(
                    session_id=db.session_id,
                    sql=(
                        "SELECT summary FROM memory_index "
                        "WHERE index_id = '00000000-0000-0000-0000-000000000001'"
                    ),
                ),
            )
        async with repo.pool.connection() as conn:
            for statement in (
                "DELETE FROM mcp_memory.memory_index_revision",
                "DROP TABLE mcp_memory.memory_index_revision",
                "SELECT payload_text FROM session.raw_archive_record",
            ):
                with pytest.raises(psycopg.Error):
                    await conn.execute(statement)
                await conn.rollback()

    async def test_unbounded_lookup_and_byte_limit_are_enforced(self, real_index) -> None:
        db, repo, identity, use_case, query, raw = real_index
        created = await use_case.create(identity, self.input_for(identity, raw))
        with pytest.raises(SqlRejected):
            await query.execute(
                identity,
                MemoryIndexQueryInput(
                    session_id=db.session_id,
                    sql=(
                        "SELECT summary FROM memory_index "
                        f"WHERE index_id = '{created.index.index_id}' LIMIT ALL"
                    ),
                    timeout_ms=20,
                ),
            )
        filtered = await query.execute(
            identity,
            MemoryIndexQueryInput(
                session_id=db.session_id,
                sql=(
                    "SELECT index_id, summary FROM memory_index "
                    "WHERE summary ILIKE '%发布凭证%' AND tags @> '[\"核验\"]' "
                    "AND created_at >= '2000-01-01T00:00:00Z' "
                    "ORDER BY created_at DESC LIMIT 10"
                ),
            ),
        )
        assert [row["summary"] for row in filtered.rows] == ["摘要不是发布凭证"]
        either = await query.execute(
            identity,
            MemoryIndexQueryInput(
                session_id=db.session_id,
                sql=(
                    "SELECT index_id FROM memory_index "
                    f"WHERE index_id = '{created.index.index_id}' "
                    "OR record_id = '00000000-0000-0000-0000-000000000099' LIMIT 10"
                ),
            ),
        )
        assert [row["index_id"] for row in either.rows] == [created.index.index_id]
        result = await query.execute(
            identity,
            MemoryIndexQueryInput(
                session_id=db.session_id,
                sql=f"SELECT summary FROM memory_index WHERE index_id = '{created.index.index_id}'",
                byte_limit=2,
            ),
        )
        assert result.rows == []
        assert result.truncated is True

    async def test_cross_tenant_and_other_actor_references_are_atomic(self, real_index) -> None:
        db, repo, identity, use_case, _, raw = real_index
        other_tenant, other_task, other_actor = uuid4(), uuid4(), uuid4()
        with psycopg.connect(db.dsn(), autocommit=True) as conn:
            conn.execute("INSERT INTO identity.tenant VALUES (%s,'other')", (other_tenant,))
            conn.execute(
                "INSERT INTO identity.user VALUES (%s,%s,'member',true)",
                (other_actor, db.tenant_id),
            )
            conn.execute(
                "INSERT INTO session.session VALUES (%s,%s,%s,'research_task','active')",
                (other_task, other_tenant, other_actor),
            )
            for target in (
                {
                    **raw,
                    "id": uuid4(),
                    "user_id": other_actor,
                    "actor_id": f"teammate:{uuid4()}",
                    "actor_kind": "teammate",
                },
                {
                    **raw,
                    "id": uuid4(),
                    "tenant_id": other_tenant,
                    "session_id": other_task,
                    "user_id": other_actor,
                    "actor_id": "other-main",
                },
            ):
                conn.execute(
                    "INSERT INTO session.raw_archive_record "
                    "(id,tenant_id,session_id,user_id,run_id,sequence,actor_kind,actor_id,role,kind,"
                    "sha256,completed_at) "
                    "VALUES (%(id)s,%(tenant_id)s,%(session_id)s,%(user_id)s,'run-other',2,"
                    "%(actor_kind)s,%(actor_id)s,'member','tool_call.completed',%(sha256)s,now())",
                    target,
                )
                with pytest.raises(MemoryIndexForbidden):
                    await use_case.create(identity, self.input_for(identity, target))
        with psycopg.connect(db.dsn()) as conn:
            assert (
                conn.execute("SELECT count(*) FROM mcp_memory.memory_index_revision").fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT count(*) FROM mcp_memory.memory_event WHERE index_id IS NOT NULL"
                ).fetchone()[0]
                == 0
            )

    async def test_actual_read_role_cannot_bypass_view_or_scan_base_table(self, real_index) -> None:
        db, repo, identity, use_case, query, raw = real_index
        created = await use_case.create(identity, self.input_for(identity, raw))
        sql = (
            PostgresSelectPolicy(identity, db.session_id, row_limit=100)
            .compile(
                f"SELECT index_id FROM memory_index WHERE index_id = '{created.index.index_id}'"
            )
            .sql
        )
        async with repo.pool.connection() as conn:
            await conn.execute("BEGIN")
            await conn.execute("SET LOCAL ROLE mcp_memory_read_test")
            await conn.execute(
                "SELECT set_config('sextans.tenant_id',%s,true)", (str(db.tenant_id),)
            )
            await conn.execute(
                "SELECT set_config('sextans.session_id',%s,true)", (str(db.session_id),)
            )
            await conn.execute(
                "SELECT set_config('sextans.actor_id',%s,true)", (identity.actor_id,)
            )
            await conn.execute("SELECT set_config('sextans.role','member',true)")
            plan = await (await conn.execute("EXPLAIN (FORMAT JSON) " + sql)).fetchone()
            assert "memory_index_scoped" in str(plan)
            assert "Seq Scan on memory_index_revision" not in str(plan)
            for statement in (
                "SELECT summary FROM mcp_memory.memory_index_revision",
                "INSERT INTO mcp_memory.memory_index_revision "
                "SELECT * FROM mcp_memory.memory_index_revision",
                "DROP TABLE mcp_memory.memory_index_revision",
            ):
                with pytest.raises(
                    (psycopg.errors.InsufficientPrivilege, psycopg.errors.InvalidTableDefinition)
                ):
                    await conn.execute(statement)
                await conn.rollback()
                await conn.execute("BEGIN")
                await conn.execute("SET LOCAL ROLE mcp_memory_read_test")
                assert (await (await conn.execute("SELECT current_user")).fetchone())[
                    "current_user"
                ] == "mcp_memory_read_test"

    async def test_database_statement_timeout_cancels_a_running_query(self, real_index) -> None:
        _, repo, *_ = real_index
        async with repo.pool.connection() as conn:
            await conn.execute("BEGIN")
            await conn.execute("SET LOCAL ROLE mcp_memory_read_test")
            await conn.execute("SELECT set_config('statement_timeout','20ms',true)")
            with pytest.raises(psycopg.errors.QueryCanceled):
                await conn.execute("SELECT pg_sleep(1)")

    async def test_concurrent_idempotent_create_has_one_revision_and_event(
        self, real_index
    ) -> None:
        db, repo, identity, use_case, query, raw = real_index
        first, second = await asyncio.gather(
            use_case.create(identity, self.input_for(identity, raw)),
            use_case.create(identity, self.input_for(identity, raw)),
        )
        assert first.index == second.index
        assert first.events == [] or second.events == []
        assert len(first.events) + len(second.events) == 1
        with psycopg.connect(db.dsn()) as conn:
            assert (
                conn.execute("SELECT count(*) FROM mcp_memory.memory_index_revision").fetchone()[0]
                == 1
            )
            assert (
                conn.execute(
                    "SELECT count(*) FROM mcp_memory.memory_event WHERE index_id IS NOT NULL"
                ).fetchone()[0]
                == 1
            )

    async def test_assigned_teammate_queries_only_own_index_at_database_scope(
        self, real_index
    ) -> None:
        db, repo, identity, use_case, _, raw = real_index
        created = await use_case.create(identity, self.input_for(identity, raw))
        teammate_id = uuid4()
        actor_id = f"teammate:{teammate_id}"
        teammate = ActorIdentity(
            db.tenant_id,
            db.owner_id,
            db.session_id,
            "member",
            actor_kind="teammate",
            actor_id=actor_id,
            allowed_tools=frozenset(
                {"memory_index_create", "memory_index_query", "memory_raw_record_read"}
            ),
            teammate_id=teammate_id,
        )
        with psycopg.connect(db.dsn(), autocommit=True) as conn:
            conn.execute(
                """INSERT INTO session.raw_archive_record (
                id,tenant_id,session_id,user_id,run_id,sequence,actor_kind,actor_id,role,kind,
                sha256,completed_at) VALUES (%s,%s,%s,%s,'run-teammate',2,
                'teammate',%s,'member','message.completed',%s,now())""",
                (uuid4(), db.tenant_id, db.session_id, db.owner_id, actor_id, "b" * 64),
            )
        other_raw = self.conn_rows(
            db, "SELECT * FROM session.raw_archive_record WHERE run_id='run-teammate'"
        )[0]
        authorization = MemoryAuthorization()
        access = PostgresTaskAccessRepository(repo)
        teammate_use_case = MemoryIndexUseCase(
            PostgresMemoryIndexRepository(repo),
            access,
            PostgresRawReferenceRepository(repo),
            authorization,
        )
        own = await teammate_use_case.create(
            teammate, self.input_for(teammate, other_raw, "own-index")
        )
        query = QueryMemoryIndex(
            PostgresMemoryQuery(repo, "mcp_memory_read_test"), access, authorization
        )
        own_rows = await query.execute(
            teammate,
            MemoryIndexQueryInput(
                session_id=db.session_id,
                sql=f"SELECT index_id FROM memory_index WHERE index_id = '{own.index.index_id}'",
            ),
        )
        hidden_rows = await query.execute(
            teammate,
            MemoryIndexQueryInput(
                session_id=db.session_id,
                sql=(
                    "SELECT index_id FROM memory_index WHERE index_id = "
                    f"'{created.index.index_id}'"
                ),
            ),
        )
        assert own_rows.row_count == 1
        assert own.index.actor_id == actor_id
        assert hidden_rows.rows == []
