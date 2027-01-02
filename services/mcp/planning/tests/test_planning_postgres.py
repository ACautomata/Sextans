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
    ReportSeeder,
)

_seeder = ReportSeeder()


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
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
            assert {"report_submission", "report_publication"} <= tables
            schemas = {
                row[0]
                for row in conn.execute(
                    "SELECT nspname FROM pg_namespace "
                    "WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'"
                ).fetchall()
            }
            assert schemas == {"public"}
            fks = conn.execute(
                "SELECT conname FROM pg_constraint WHERE contype = 'f' AND conrelid IN "
                "('public.report_submission'::regclass, "
                "'public.report_publication'::regclass)"
            ).fetchall()
            assert fks == []
            sub_cols = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'report_submission'"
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
                    "WHERE table_schema = 'public' AND table_name = 'report_publication'"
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
                    "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' "
                    "AND tablename = 'report_submission' AND indexdef ILIKE '%UNIQUE%'"
                ).fetchall()
            ]
            assert any("operation_id" in d and "operation_id IS NOT NULL" in d for d in defs)

    def test_triggers_reject_update_and_delete_on_both_tables(self, database: DbHandle) -> None:
        sub_id = str(uuid4())
        pub_id = str(uuid4())
        with psycopg.connect(database.owner_url(), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO report_submission ("
                "id, tenant_id, session_id, user_id, report_id, payload, input_hash, reason) "
                f"VALUES ('{sub_id}', gen_random_uuid(), gen_random_uuid(), 'u1', '{uuid4()}', "
                "'{}', 'h', '通过')"
            )
            conn.execute(
                "INSERT INTO report_publication ("
                "artifact_id, report_id, submission_id, tenant_id, session_id, user_id, "
                "title, goal, card, payload) "
                f"VALUES ('{pub_id}', '{uuid4()}', '{sub_id}', gen_random_uuid(), "
                "gen_random_uuid(), 'u1', '标题', '目标', '{}', '{}')"
            )
            statements = [
                f"UPDATE report_submission SET reason = '改' WHERE id = '{sub_id}'",
                f"DELETE FROM report_submission WHERE id = '{sub_id}'",
                f"UPDATE report_publication SET title = '改' WHERE artifact_id = '{pub_id}'",
                f"DELETE FROM report_publication WHERE artifact_id = '{pub_id}'",
            ]
            for statement in statements:
                with pytest.raises(psycopg.errors.RaiseException), conn.transaction():
                    conn.execute(statement)
            counts = conn.execute(
                "SELECT "
                "(SELECT count(*) FROM report_submission), "
                "(SELECT count(*) FROM report_publication)"
            ).fetchone()
        assert counts == (1, 1)

    def test_role_owns_public_schema_and_other_mcp_roles_cannot_connect(
        self, database: DbHandle
    ) -> None:
        with psycopg.connect(database.owner_url()) as conn:
            assert conn.execute("SELECT current_user").fetchone()[0] == "mcp_planning"
            assert conn.execute(
                "SELECT count(*) FROM pg_roles WHERE rolname = 'mcp_planning_read'"
            ).fetchone()[0] == 0
            owners = {
                row[0]
                for row in conn.execute(
                    "SELECT tableowner FROM pg_tables "
                    "WHERE schemaname = 'public' AND tablename IN "
                    "('report_submission', 'report_publication')"
                ).fetchall()
            }
            assert owners == {"mcp_planning"}

            # Owner can insert into its own submission table in a write transaction.
            with conn.transaction():
                conn.execute(_seeder.insert_submission_sql("perm"))
            conn.rollback()

        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(database.role_dsn("mcp_numerics"), connect_timeout=3)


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
