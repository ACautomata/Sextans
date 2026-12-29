from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from django.conf import settings
from django.core.management import call_command
from django.db import connections
from django.db.utils import load_backend
from django.test import override_settings
from psycopg.errors import CheckViolation, InsufficientPrivilege

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS_DIR = REPO_ROOT / "services/control-plane/adapter/db/session/migrations"
INITDB_DIR = REPO_ROOT / "deploy/compose/initdb"
BASE_MIGRATION = "0030_authoritative_read_grants"
TARGET_MIGRATION = "0032_experiment_planning_report_type"


class PlanningMigrationDatabase:
    def __init__(self) -> None:
        self.name = f"test_sextans_193_{uuid4().hex}"
        config = settings.DATABASES["default"]
        self.host = config["HOST"]
        self.port = config["PORT"]
        self.user = config["USER"]
        self.password = config["PASSWORD"]
        self.dsn = (
            f"host={self.host} port={self.port} user={self.user} password={self.password}"
        )

    def create(self) -> None:
        with psycopg.connect(f"{self.dsn} dbname=postgres", autocommit=True) as postgres:
            postgres.execute(f'CREATE DATABASE "{self.name}"')
        with psycopg.connect(self.db_dsn(), autocommit=True) as database:
            database.execute("CREATE SCHEMA session")
            database.execute("CREATE SCHEMA identity")

    def drop(self) -> None:
        with psycopg.connect(f"{self.dsn} dbname=postgres", autocommit=True) as postgres:
            postgres.execute(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')

    def db_dsn(self, dbname: str | None = None) -> str:
        return f"{self.dsn} dbname={dbname or self.name}"

    @contextmanager
    def context(self) -> Iterator[None]:
        original = {alias: connections[alias] for alias in connections}
        connections.close_all()
        databases = {
            alias: {
                **cfg,
                "NAME": self.name,
                "TEST": {"MIRROR": None, "NAME": None},
            }
            for alias, cfg in settings.DATABASES.items()
        }
        try:
            with override_settings(DATABASES=databases):
                for alias, cfg in databases.items():
                    connections[alias] = load_backend(cfg["ENGINE"]).DatabaseWrapper(
                        cfg, alias
                    )
                yield
        finally:
            connections.close_all()
            for alias, connection in original.items():
                connections[alias] = connection

    def seed_session_and_artifacts(self, types: list[str]) -> None:
        session_id = uuid4()
        now = datetime.now(UTC)
        with psycopg.connect(self.db_dsn(), autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO session.session"
                    " (id, tenant_id, user_id, stage, status, depth, created_at, updated_at,"
                    " review_mode, run_state, kind, waiting_for)"
                    " VALUES (%s, %s, %s, NULL, 'active', 0, %s, %s,"
                    " 'auto', 'idle', 'research_task', '[]'::jsonb)",
                    (session_id, uuid4(), uuid4(), now, now),
                )
                for index, artifact_type in enumerate(types):
                    cur.execute(
                        "INSERT INTO session.artifact"
                        " (id, tenant_id, session_id, artifact_type, title, summary, payload,"
                        " refs, status, validation_state, revision, created_at)"
                        " VALUES (%s, %s, %s, %s, %s, '', '{}'::jsonb, '[]'::jsonb,"
                        " 'pending_review', 'unverified', 1, %s)",
                        (uuid4(), uuid4(), session_id, artifact_type, f"产物{index}", now),
                    )
            conn.commit()

    def run_sql_as_role(self, role: str, statements: list[str], *, fetch: bool = False) -> list:
        results = []
        with psycopg.connect(self.db_dsn(), autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute(f'SET LOCAL ROLE "{role}"')
                for statement in statements:
                    cur.execute(statement)
                    if fetch and cur.description is not None:
                        results.append(cur.fetchall())
            conn.rollback()
        return results

    def run_psql_sql(self, filename: str, sql_text: str, work_dir: Path) -> None:
        target = work_dir / filename
        target.write_text(sql_text, encoding="utf-8")
        env = dict(os.environ)
        env["PGPASSWORD"] = str(self.password)
        completed = subprocess.run(
            [
                "psql",
                "-h",
                str(self.host),
                "-p",
                str(self.port),
                "-U",
                str(self.user),
                "-d",
                self.name,
                "-v",
                "ON_ERROR_STOP=1",
                "-f",
                str(target),
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert completed.returncode == 0, completed.stderr


class TestExperimentPlanningMigrations:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_clean_database_roles_grants_and_five_value_constraint(self, tmp_path) -> None:
        database = PlanningMigrationDatabase()
        database.create()
        try:
            with database.context():
                call_command(
                    "migrate",
                    "session_db",
                    TARGET_MIGRATION,
                    database="session",
                    verbosity=0,
                    interactive=False,
                )
                database.seed_session_and_artifacts(
                    [
                        "molecule_candidates",
                        "formulation_candidates",
                        "evidence_list",
                        "experiment_plan",
                        "experiment_planning_report",
                    ],
                )
            self.assert_roles_and_least_privilege(database)
            self.assert_invalid_artifact_type_rejected(database)
            self.assert_init_scripts_idempotent_and_least_privilege(database, tmp_path)
        finally:
            database.drop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_upgrade_from_0030_preserves_legacy_rows_and_reverses(self) -> None:
        database = PlanningMigrationDatabase()
        database.create()
        try:
            with database.context():
                call_command(
                    "migrate",
                    "session_db",
                    BASE_MIGRATION,
                    database="session",
                    verbosity=0,
                    interactive=False,
                )
                legacy_types = [
                    "molecule_candidates",
                    "formulation_candidates",
                    "evidence_list",
                    "experiment_plan",
                ]
                database.seed_session_and_artifacts(legacy_types)
            self.assert_artifact_type_rejected(database, "experiment_planning_report")

            with database.context():
                call_command(
                    "migrate",
                    "session_db",
                    TARGET_MIGRATION,
                    database="session",
                    verbosity=0,
                    interactive=False,
                )
                database.seed_session_and_artifacts(["experiment_planning_report"])
                with psycopg.connect(database.db_dsn(), autocommit=True) as conn:
                    rows = conn.execute(
                        "SELECT artifact_type, count(*) FROM session.artifact "
                        "GROUP BY artifact_type"
                    ).fetchall()
                    counts = dict(rows)
                    assert all(counts[item] == 1 for item in legacy_types)
                    assert counts["experiment_planning_report"] == 1

                with psycopg.connect(database.db_dsn(), autocommit=True) as conn:
                    conn.execute(
                        "DELETE FROM session.artifact "
                        "WHERE artifact_type = 'experiment_planning_report'"
                    )
                call_command(
                    "migrate",
                    "session_db",
                    BASE_MIGRATION,
                    database="session",
                    verbosity=0,
                    interactive=False,
                )
                call_command(
                    "migrate",
                    "session_db",
                    TARGET_MIGRATION,
                    database="session",
                    verbosity=0,
                    interactive=False,
                )
            self.assert_roles_and_least_privilege(database)
        finally:
            database.drop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_0031_runs_under_non_superuser_owner_role(self) -> None:
        database = PlanningMigrationDatabase()
        database.create()
        role_name = f"planning_migrator_{uuid4().hex[:12]}"
        try:
            with database.context():
                call_command(
                    "migrate",
                    "session_db",
                    BASE_MIGRATION,
                    database="session",
                    verbosity=0,
                    interactive=False,
                )
            with psycopg.connect(database.db_dsn(), autocommit=True) as admin:
                admin.execute(f'CREATE ROLE "{role_name}" NOLOGIN NOCREATEROLE')
            sql_0031 = TestExperimentPlanningMigrations.migration_sql(
                "0031_numerical_planning_roles.py"
            )
            with psycopg.connect(database.db_dsn(), autocommit=False) as conn:
                with conn.cursor() as cur:
                    cur.execute(f'ALTER SCHEMA session OWNER TO "{role_name}"')
                    cur.execute(f'ALTER TABLE session.tool_call OWNER TO "{role_name}"')
                    cur.execute(f'SET LOCAL ROLE "{role_name}"')
                    cur.execute(sql_0031)
                conn.commit()
            rows = database.run_sql_as_role(
                "mcp_planning_read", ["SELECT count(*) FROM session.tool_call"], fetch=True
            )
            assert isinstance(rows[0], list)
        finally:
            database.drop()
            with psycopg.connect(database.dsn + " dbname=postgres", autocommit=True) as admin:
                admin.execute(f'DROP ROLE IF EXISTS "{role_name}"')

    def assert_artifact_type_rejected(
        self, database: PlanningMigrationDatabase, value: str
    ) -> None:
        with psycopg.connect(database.db_dsn(), autocommit=False) as conn:
            with pytest.raises(CheckViolation), conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO session.artifact"
                    " (id, tenant_id, session_id, artifact_type, title, summary, payload,"
                    " refs, status, validation_state, revision, created_at)"
                    " VALUES (%s, %s, (SELECT id FROM session.session LIMIT 1),"
                    " %s, 'bad', '', '{}'::jsonb, '[]'::jsonb, 'pending_review',"
                    " 'unverified', 1, now())",
                    (uuid4(), uuid4(), value),
                )
            conn.rollback()

    def assert_roles_and_least_privilege(self, database: PlanningMigrationDatabase) -> None:
        with psycopg.connect(database.db_dsn()) as conn:
            roles = {
                row[0]: (row[1], row[2])
                for row in conn.execute(
                    "SELECT rolname, rolcanlogin, rolinherit FROM pg_roles"
                    " WHERE rolname IN ('mcp_numerics', 'mcp_planning', 'mcp_planning_read')"
                ).fetchall()
            }
            assert roles == {
                "mcp_numerics": (True, False),
                "mcp_planning": (True, False),
                "mcp_planning_read": (False, True),
            }
            member = conn.execute(
                "SELECT pg_has_role('mcp_planning', 'mcp_planning_read', 'MEMBER')"
            ).fetchone()[0]
            assert member is True

        rows = database.run_sql_as_role(
            "mcp_planning_read", ["SELECT tool_call_id FROM session.tool_call"], fetch=True
        )
        assert isinstance(rows[0], list)
        for denied_sql in (
            "UPDATE session.tool_call SET status = status",
            "DELETE FROM session.tool_call",
            "SELECT count(*) FROM session.session",
            "SELECT count(*) FROM session.artifact",
        ):
            with pytest.raises(InsufficientPrivilege):
                database.run_sql_as_role("mcp_planning_read", [denied_sql])
        with pytest.raises(InsufficientPrivilege):
            database.run_sql_as_role(
                "mcp_numerics", ["SELECT count(*) FROM session.tool_call"]
            )
        with pytest.raises(InsufficientPrivilege):
            database.run_sql_as_role(
                "mcp_planning", ["SELECT count(*) FROM session.tool_call"]
            )

    def assert_invalid_artifact_type_rejected(self, database: PlanningMigrationDatabase) -> None:
        self.assert_artifact_type_rejected(database, "bogus_type")

    def assert_init_scripts_idempotent_and_least_privilege(
        self, database: PlanningMigrationDatabase, tmp_path: Path
    ) -> None:
        with psycopg.connect(database.db_dsn(), autocommit=True) as conn:
            for role in ("control_plane", "agent_runtime", "mcp_memory", "mcp_memory_read"):
                conn.execute(
                    f'DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = \'{role}\')'
                    f" THEN CREATE ROLE {role} NOLOGIN; END IF; END $$"
                )
            conn.execute("CREATE SCHEMA IF NOT EXISTS mcp_memory AUTHORIZATION mcp_memory")
            conn.execute("ALTER SCHEMA session OWNER TO control_plane")
            conn.execute("ALTER SCHEMA identity OWNER TO control_plane")
            for table in ("session", "artifact", "tool_call", "raw_archive_record"):
                conn.execute(f"ALTER TABLE session.{table} OWNER TO control_plane")
            conn.execute("CREATE TABLE IF NOT EXISTS identity.user (id uuid PRIMARY KEY)")
            conn.execute("ALTER TABLE identity.user OWNER TO control_plane")
            conn.execute("ALTER TABLE session.raw_archive_record OWNER TO control_plane")
            conn.execute(
                "ALTER FUNCTION session.complete_raw_archive_record(uuid) OWNER TO control_plane"
            )
            for table in ("hot_note_current", "hot_note_revision", "memory_index_revision"):
                conn.execute(
                    f"CREATE TABLE IF NOT EXISTS mcp_memory.{table} (id integer)"
                )
                conn.execute(f"ALTER TABLE mcp_memory.{table} OWNER TO mcp_memory")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS session.raw_archive_search_entry ("
                "record_id uuid PRIMARY KEY, content_text text)"
            )
            conn.execute(
                "ALTER TABLE session.raw_archive_search_entry OWNER TO control_plane"
            )
            conn.execute(
                "CREATE OR REPLACE VIEW mcp_memory.raw_archive_canonical_scoped "
                "AS SELECT record_id FROM session.raw_archive_search_entry"
            )
            conn.execute(
                "ALTER VIEW mcp_memory.raw_archive_canonical_scoped OWNER TO mcp_memory"
            )

        three_sql = (INITDB_DIR / "03-existing-database-provisioning.sql").read_text(
            encoding="utf-8"
        )
        database.run_psql_sql("03-provision.sql", three_sql, tmp_path)
        database.run_psql_sql("03-provision.sql", three_sql, tmp_path)

        two_text = (INITDB_DIR / "02-runtime-least-privilege.sql").read_text(
            encoding="utf-8"
        ).replace("\\connect sextans", f'\\connect "{database.name}"')
        database.run_psql_sql("02-grants.sql", two_text, tmp_path)
        database.run_psql_sql("02-grants.sql", two_text, tmp_path)

        rows = database.run_sql_as_role(
            "mcp_planning_read", ["SELECT count(*) FROM session.tool_call"], fetch=True
        )
        assert isinstance(rows[0], list)
        for denied_sql in (
            "SELECT count(*) FROM session.session",
            "UPDATE session.tool_call SET status = status",
            "CREATE TABLE mcp_planning.forbidden_table (id int)",
        ):
            with pytest.raises(InsufficientPrivilege):
                database.run_sql_as_role("mcp_planning_read", [denied_sql])

    @staticmethod
    def migration_sql(filename: str) -> str:
        namespace: dict = {}
        exec((MIGRATIONS_DIR / filename).read_text(encoding="utf-8"), namespace)
        return namespace["Migration"].operations[0].sql


class TestInitSqlStaticContracts:
    def test_01_roles_parameterized_and_read_role_minimal(self) -> None:
        sql = (INITDB_DIR / "01-schemas.sql").read_text(encoding="utf-8")
        assert "MCP_NUMERICS_DB_USER" in sql and "MCP_NUMERICS_DB_PASSWORD" in sql
        assert "MCP_PLANNING_DB_USER" in sql and "MCP_PLANNING_DB_PASSWORD" in sql
        assert "CREATE ROLE mcp_numerics" not in sql
        assert "CREATE ROLE mcp_planning" not in sql
        assert "GRANT SELECT ON session.tool_call TO :" not in sql

    def test_02_and_0031_only_grant_tool_call_select_to_read_role(self) -> None:
        two = " ".join((INITDB_DIR / "02-runtime-least-privilege.sql").read_text().split())
        assert "GRANT SELECT ON session.tool_call TO mcp_planning_read;" in two
        assert "session.session TO mcp_planning_read" not in two
        assert "TO mcp_numerics" not in two
        namespace: dict = {}
        exec(
            (MIGRATIONS_DIR / "0031_numerical_planning_roles.py").read_text(encoding="utf-8"),
            namespace,
        )
        migration = " ".join(namespace["Migration"].operations[0].sql.split())
        assert "GRANT SELECT ON session.tool_call TO mcp_planning_read" in migration
        assert "session.session TO mcp_planning_read" not in migration
