from __future__ import annotations

import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from planning.adapter.db.run_log import PostgresRunLogRepository
from planning.application.reporting.model import RunLogRecord
from postgres_harness import (
    DbHandle,
    PlanningPostgresCluster,
    ToolCallSeeder,
)
from psycopg_pool import AsyncConnectionPool


class PostgresTestFixtures:
    @pytest.fixture
    def database(self, planning_cluster: PlanningPostgresCluster) -> Iterator[DbHandle]:
        name = planning_cluster.create_database()
        try:
            yield DbHandle(cluster=planning_cluster, name=name)
        finally:
            planning_cluster.drop_database(name)

    @pytest.fixture
    async def run_log_pool(self, database: DbHandle) -> AsyncIterator[AsyncConnectionPool]:
        pool = AsyncConnectionPool(
            conninfo=database.owner_url(), open=False, min_size=1, max_size=4
        )
        await pool.open()
        try:
            yield pool
        finally:
            await pool.close()


_fixtures = PostgresTestFixtures()
database = _fixtures.database
run_log_pool = _fixtures.run_log_pool
_seeder = ToolCallSeeder()


class TestPlanningTablesAndRoles:
    def test_tables_have_expected_columns_checks_and_no_session_fks(
        self, database: DbHandle
    ) -> None:
        with psycopg.connect(database.owner_url()) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'mcp_planning'"
                ).fetchall()
            }
            assert {"report_submission", "report_publication"} <= tables
            fks = conn.execute(
                "SELECT conname FROM pg_constraint WHERE contype = 'f' AND conrelid IN "
                "('mcp_planning.report_submission'::regclass, "
                "'mcp_planning.report_publication'::regclass)"
            ).fetchall()
            assert fks == []
            sub_cols = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'mcp_planning' AND table_name = 'report_submission'"
                ).fetchall()
            }
            assert {
                "id",
                "tenant_id",
                "session_id",
                "user_id",
                "tool_call_id",
                "operation_id",
                "submission_kind",
                "report_id",
                "payload",
                "input_hash",
                "validation",
                "validation_status",
                "passed",
                "rule_set_version",
                "implementation_version",
                "evidence_snapshot",
                "evidence_hash",
                "reason",
                "created_at",
            } <= sub_cols
            checks = conn.execute(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = 'mcp_planning.report_submission'::regclass AND contype = 'c'"
            ).fetchall()
            defs = " ".join(row[0] for row in checks)
            assert "validate_only" in defs
            assert "passed_with_warnings" in defs
            assert "indeterminate" in defs

    def test_partial_unique_index_on_operation_id_only_for_non_null(
        self, database: DbHandle
    ) -> None:
        with psycopg.connect(database.owner_url()) as conn:
            defs = [
                row[0]
                for row in conn.execute(
                    "SELECT indexdef FROM pg_indexes WHERE schemaname = 'mcp_planning' "
                    "AND tablename = 'report_submission' AND indexdef ILIKE '%UNIQUE%'"
                ).fetchall()
            ]
            assert any("operation_id" in d and "operation_id IS NOT NULL" in d for d in defs)

    def test_triggers_reject_update_and_delete_on_both_tables(self, database: DbHandle) -> None:
        sub_id = str(uuid4())
        pub_id = str(uuid4())
        with psycopg.connect(database.owner_url(), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO mcp_planning.report_submission ("
                "id, tenant_id, session_id, user_id, submission_kind, payload, input_hash, "
                "validation, validation_status, passed, rule_set_version, implementation_version, "
                "evidence_snapshot, evidence_hash, reason) VALUES ("
                f"'{sub_id}', gen_random_uuid(), gen_random_uuid(), 'u1', 'validate_only', "
                "'{}', 'h', '{}', 'passed', true, 'v1', 'i1', '[]', 'eh', '通过')"
            )
            conn.execute(
                "INSERT INTO mcp_planning.report_publication ("
                "artifact_id, report_id, submission_id, tenant_id, session_id, user_id, "
                "title, goal, card, payload, validation_id, validation, "
                "rule_set_version, implementation_version) "
                f"VALUES ('{pub_id}', '{uuid4()}', '{sub_id}', gen_random_uuid(), "
                "gen_random_uuid(), 'u1', '标题', '目标', '{}', '{}', 'val-1', '{}', 'v1', 'i1')"
            )
            statements = [
                f"UPDATE mcp_planning.report_submission SET reason = '改' WHERE id = '{sub_id}'",
                f"DELETE FROM mcp_planning.report_submission WHERE id = '{sub_id}'",
                f"UPDATE mcp_planning.report_publication SET title = '改' "
                f"WHERE artifact_id = '{pub_id}'",
                f"DELETE FROM mcp_planning.report_publication WHERE artifact_id = '{pub_id}'",
            ]
            for statement in statements:
                with pytest.raises(psycopg.errors.RaiseException), conn.transaction():
                    conn.execute(statement)
            counts = conn.execute(
                "SELECT "
                "(SELECT count(*) FROM mcp_planning.report_submission), "
                "(SELECT count(*) FROM mcp_planning.report_publication)"
            ).fetchone()
        assert counts == (1, 1)

    def test_role_permission_matrix_and_read_only_transaction_isolation(
        self, database: DbHandle
    ) -> None:
        tenant_id, session_id, user_id = str(uuid4()), str(uuid4()), str(uuid4())
        _seeder.seed_session(database, tenant_id, session_id, user_id)
        _seeder.seed_tool_call(database, tenant_id, session_id, "tc-perm")

        with psycopg.connect(database.owner_url()) as conn:
            # mcp_planning is NOINHERIT: direct SELECT on session.tool_call must be denied.
            with pytest.raises(psycopg.ProgrammingError), conn.transaction():
                conn.execute("SELECT count(*) FROM session.tool_call")

            # Owner can insert into its own submission table in a write transaction.
            with conn.transaction():
                conn.execute(_seeder.insert_submission_sql("perm"))
            conn.rollback()

            # Read-only transaction under mcp_planning_read.
            with conn.transaction():
                conn.execute("SET LOCAL TRANSACTION READ ONLY")
                conn.execute('SET LOCAL ROLE "mcp_planning_read"')
                assert conn.execute("SELECT current_user").fetchone()[0] == "mcp_planning_read"
                assert conn.execute("SELECT count(*) FROM session.tool_call").fetchone()[0] == 1

                with pytest.raises(psycopg.ProgrammingError), conn.transaction():
                    conn.execute("SELECT count(*) FROM session.session")

                for bad_sql in (
                    "INSERT INTO session.tool_call (id) VALUES (gen_random_uuid())",
                    "UPDATE session.tool_call SET status = 'error'",
                    "DELETE FROM session.tool_call",
                    "INSERT INTO mcp_planning.report_submission (id) VALUES (gen_random_uuid())",
                    "UPDATE mcp_planning.report_submission SET reason = 'x'",
                    "DELETE FROM mcp_planning.report_publication",
                ):
                    with pytest.raises(psycopg.DatabaseError), conn.transaction():
                        conn.execute(bad_sql)

            # After read-only transaction ends, role and read-write mode are restored.
            assert conn.execute("SELECT current_user").fetchone()[0] == "mcp_planning"
            with conn.transaction():
                conn.execute(_seeder.insert_submission_sql("after-read"))

        # Even outside a READ ONLY transaction, mcp_planning_read alone cannot write.
        with (
            psycopg.connect(database.owner_url()) as conn,
            pytest.raises(psycopg.ProgrammingError),
            conn.transaction(),
        ):
            conn.execute('SET LOCAL ROLE "mcp_planning_read"')
            conn.execute(
                "INSERT INTO mcp_planning.report_submission (id) VALUES (gen_random_uuid())"
            )

        # mcp_numerics has zero session schema privileges.
        with (
            psycopg.connect(database.role_dsn("mcp_numerics")) as conn,
            pytest.raises(psycopg.ProgrammingError),
            conn.transaction(),
        ):
            conn.execute("SELECT count(*) FROM session.tool_call")


class TestPostgresRunLogRepository:
    async def test_queries_tenant_tool_calls_without_session_filter(
        self, database: DbHandle, run_log_pool: AsyncConnectionPool
    ) -> None:
        tenant_a, tenant_b = str(uuid4()), str(uuid4())
        user_id = str(uuid4())
        s1, s2, s3 = str(uuid4()), str(uuid4()), str(uuid4())
        for sid, tid in ((s1, tenant_a), (s2, tenant_a), (s3, tenant_b)):
            _seeder.seed_session(database, tid, sid, user_id)
        _seeder.seed_tool_call(database, tenant_a, s1, "tc-ok")
        _seeder.seed_tool_call(database, tenant_a, s2, "tc-other-session")
        _seeder.seed_tool_call(
            database, tenant_a, s1, "tc-pending", status="pending", output_json=None
        )
        _seeder.seed_tool_call(database, tenant_b, s3, "tc-cross-tenant")

        repo = PostgresRunLogRepository(run_log_pool)
        rows = await repo.find_by_tool_call_ids(
            tenant_a, ["tc-ok", "tc-other-session", "tc-pending", "tc-cross-tenant"]
        )
        assert all(isinstance(row, RunLogRecord) for row in rows)
        by_id = {row.tool_call_id: row for row in rows}
        assert set(by_id) == {"tc-ok", "tc-other-session", "tc-pending"}
        assert by_id["tc-other-session"].session_id == s2
        assert by_id["tc-pending"].status == "pending"
        assert by_id["tc-pending"].output is None
        assert isinstance(by_id["tc-ok"].created_at, str)

        assert await repo.find_by_tool_call_ids(tenant_a, []) == []

        # Pool connections were returned clean: still mcp_planning and read-write.
        async with run_log_pool.connection() as conn:
            role = await conn.execute("SELECT current_user")
            (role_name,) = await role.fetchone()
            assert role_name == "mcp_planning"
            await conn.execute(_seeder.insert_submission_sql("pool-write"))


class TestPlanningPrivateClusterHarness:
    def test_tests_never_touch_shared_postgres_5432(
        self, planning_cluster: PlanningPostgresCluster
    ) -> None:
        assert planning_cluster.external is False
        assert planning_cluster.started is True
        assert planning_cluster.port != 5432
        assert planning_cluster.data_dir is not None
        assert str(Path(planning_cluster.data_dir).resolve()).startswith(
            str(Path(tempfile.gettempdir()).resolve())
        )
        with psycopg.connect(planning_cluster.dsn("postgres")) as conn:
            port = conn.execute("SHOW port").fetchone()[0]
        assert int(port) == planning_cluster.port
