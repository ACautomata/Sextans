from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from postgres_harness import (
    DbHandle,
    PlanningPostgresCluster,
    ToolCallSeeder,
)

_seeder = ToolCallSeeder()


class PostgresTestFixtures:
    @pytest.fixture
    def database(self, planning_cluster: PlanningPostgresCluster) -> Iterator[DbHandle]:
        name = planning_cluster.create_database()
        try:
            yield DbHandle(cluster=planning_cluster, name=name)
        finally:
            planning_cluster.drop_database(name)


_fixtures = PostgresTestFixtures()
database = _fixtures.database


class TestPlanningTablesAndRoles:
    def test_tables_have_expected_columns_and_no_session_fks(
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
            assert sub_cols == {
                "id",
                "tenant_id",
                "session_id",
                "user_id",
                "tool_call_id",
                "operation_id",
                "report_id",
                "payload",
                "input_hash",
                "reason",
                "created_at",
            }
            pub_cols = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'mcp_planning' AND table_name = 'report_publication'"
                ).fetchall()
            }
            assert pub_cols == {
                "artifact_id",
                "report_id",
                "submission_id",
                "tenant_id",
                "session_id",
                "user_id",
                "title",
                "goal",
                "card",
                "payload",
                "created_at",
            }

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
                "id, tenant_id, session_id, user_id, report_id, payload, input_hash, reason) "
                f"VALUES ('{sub_id}', gen_random_uuid(), gen_random_uuid(), 'u1', '{uuid4()}', "
                "'{}', 'h', '通过')"
            )
            conn.execute(
                "INSERT INTO mcp_planning.report_publication ("
                "artifact_id, report_id, submission_id, tenant_id, session_id, user_id, "
                "title, goal, card, payload) "
                f"VALUES ('{pub_id}', '{uuid4()}', '{sub_id}', gen_random_uuid(), "
                "gen_random_uuid(), 'u1', '标题', '目标', '{}', '{}')"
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

    def test_role_permission_matrix_has_no_session_tool_call_access(
        self, database: DbHandle
    ) -> None:
        tenant_id, session_id, user_id = str(uuid4()), str(uuid4()), str(uuid4())
        _seeder.seed_session(database, tenant_id, session_id, user_id)

        with psycopg.connect(database.owner_url()) as conn:
            assert conn.execute(
                "SELECT count(*) FROM pg_roles WHERE rolname = 'mcp_planning_read'"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT has_table_privilege('mcp_planning', c.oid, 'SELECT')"
                " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = 'session' AND c.relname = 'tool_call'"
            ).fetchone()[0] is False
            # mcp_planning is NOINHERIT: direct SELECT on session.tool_call must be denied.
            with pytest.raises(psycopg.ProgrammingError), conn.transaction():
                conn.execute("SELECT count(*) FROM session.tool_call")

            # Owner can insert into its own submission table in a write transaction.
            with conn.transaction():
                conn.execute(_seeder.insert_submission_sql("perm"))
            conn.rollback()

        # mcp_numerics has zero session schema privileges.
        with (
            psycopg.connect(database.role_dsn("mcp_numerics")) as conn,
            pytest.raises(psycopg.ProgrammingError),
            conn.transaction(),
        ):
            conn.execute("SELECT count(*) FROM session.tool_call")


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
