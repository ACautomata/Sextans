from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest
from django.conf import settings
from django.core.management import call_command
from django.db import connections
from django.db.utils import load_backend
from django.test import override_settings
from psycopg.errors import CheckViolation

EXPECTED_TABLES = {
    "artifact",
    "django_migrations",
    "audit_log",
    "event_inbox",
    "goal",
    "goal_call",
    "interrupt_resume",
    "message",
    "raw_archive_record",
    "raw_archive_search_entry",
    "review_confirmation",
    "session",
    "task_event",
    "task_event_outbox",
    "team_message",
    "team_task",
    "teammate",
    "tool_call",
}
REMOVED_TABLES = {"handoff_document", "outbox_event"}
EXPECTED_SESSION_COLUMNS = {
    "id",
    "tenant_id",
    "user_id",
    "kind",
    "title",
    "parent_session_id",
    "status",
    "review_mode",
    "run_state",
    "active_run_id",
    "last_run_id",
    "run_claimed_at",
    "waiting_for",
    "last_event_id",
    "depth",
    "created_at",
    "updated_at",
    "last_message_at",
}
EXPECTED_FUNCTIONS = {
    "audit_log_append_only",
    "complete_raw_archive_record",
    "purge_audit_logs_before",
    "raw_archive_append_only",
    "raw_archive_complete_guard",
    "session_lineage_guard",
}


class BaselineDatabase:
    def __init__(self) -> None:
        self.name = f"test_sextans_baseline_{uuid4().hex}"
        config = settings.DATABASES["default"]
        self.dsn = (
            f"host={config['HOST']} port={config['PORT']} "
            f"user={config['USER']} password={config['PASSWORD']}"
        )

    def create(self) -> None:
        with psycopg.connect(f"{self.dsn} dbname=postgres", autocommit=True) as postgres:
            postgres.execute(f'CREATE DATABASE "{self.name}"')
        with psycopg.connect(f"{self.dsn} dbname={self.name}", autocommit=True) as database:
            database.execute("CREATE SCHEMA identity")
            database.execute("CREATE SCHEMA session")

    @contextmanager
    def context(self) -> Iterator[None]:
        original = {alias: connections[alias] for alias in connections}
        connections.close_all()
        databases = {
            alias: {
                **config,
                "NAME": self.name,
                "TEST": {"MIRROR": None, "NAME": None},
            }
            for alias, config in settings.DATABASES.items()
        }
        try:
            with override_settings(DATABASES=databases):
                for alias, config in databases.items():
                    connections[alias] = load_backend(config["ENGINE"]).DatabaseWrapper(
                        config, alias
                    )
                yield
        finally:
            connections.close_all()
            for alias, connection in original.items():
                connections[alias] = connection

    def drop(self) -> None:
        with psycopg.connect(f"{self.dsn} dbname=postgres", autocommit=True) as postgres:
            postgres.execute(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')

    def connect(self) -> psycopg.Connection:
        return psycopg.connect(f"{self.dsn} dbname={self.name}")


class TestSessionBaselineMigration:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_empty_database_migrates_once_to_clean_baseline_schema(self) -> None:
        database = BaselineDatabase()
        database.create()
        try:
            with database.context():
                call_command("migrate", database="session", verbosity=0, interactive=False)
            with database.connect() as conn:
                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = 'session'"
                    ).fetchall()
                }
                assert tables == EXPECTED_TABLES
                assert not (tables & REMOVED_TABLES)

                columns = {
                    row[0]
                    for row in conn.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'session' AND table_name = 'session'"
                    ).fetchall()
                }
                assert columns == EXPECTED_SESSION_COLUMNS
                assert "stage" not in columns and "handoff_id" not in columns

                constraints = conn.execute(
                    "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'session.session'::regclass"
                ).fetchall()
                definitions = " ".join(f"{name} {definition}" for name, definition in constraints)
                assert "legacy_stage" not in definitions
                assert "stage" not in definitions
                assert "session_kind_valid" in {name for name, _ in constraints}

                functions = conn.execute(
                    "SELECT proname, prosrc FROM pg_proc p "
                    "JOIN pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE n.nspname = 'session'"
                ).fetchall()
                assert {name for name, _ in functions} >= EXPECTED_FUNCTIONS
                assert all("legacy_stage" not in (source or "") for _, source in functions)
                assert all("from_stage" not in (source or "") for _, source in functions)

                triggers = conn.execute(
                    "SELECT tgname FROM pg_trigger t "
                    "JOIN pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'session' AND NOT t.tgisinternal"
                ).fetchall()
                assert {row[0] for row in triggers} >= {
                    "audit_log_no_update_delete",
                    "raw_archive_no_update_delete",
                    "raw_archive_complete_once",
                    "session_lineage_guard_trigger",
                }

                extensions = {
                    row[0]
                    for row in conn.execute(
                        "SELECT extname FROM pg_extension"
                    ).fetchall()
                }
                assert "pg_trgm" in extensions
                indexes = {
                    row[0]
                    for row in conn.execute(
                        "SELECT indexname FROM pg_indexes WHERE schemaname = 'session'"
                    ).fetchall()
                }
                assert {
                    "raw_archive_search_bigram_gin",
                    "raw_archive_search_trgm_gin",
                    "raw_archive_search_session_seq_idx",
                } <= indexes
        finally:
            connections.close_all()
            database.drop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_session_kind_only_allows_research_task(self) -> None:
        database = BaselineDatabase()
        database.create()
        try:
            with database.context():
                call_command("migrate", database="session", verbosity=0, interactive=False)
            now = datetime.now(UTC)
            with database.connect() as conn:
                conn.execute(
                    "INSERT INTO session.session"
                    " (id, tenant_id, user_id, kind, status, depth, created_at, updated_at,"
                    " review_mode, run_state, waiting_for)"
                    " VALUES (%s, %s, %s, 'research_task', 'active', 0, %s, %s,"
                    " 'auto', 'idle', '[]'::jsonb)",
                    (uuid4(), uuid4(), uuid4(), now, now),
                )
                with pytest.raises(CheckViolation):
                    conn.execute(
                        "INSERT INTO session.session"
                        " (id, tenant_id, user_id, kind, status, depth, created_at, updated_at,"
                        " review_mode, run_state, waiting_for)"
                        " VALUES (%s, %s, %s, 'legacy_stage', 'active', 0, %s, %s,"
                        " 'auto', 'idle', '[]'::jsonb)",
                        (uuid4(), uuid4(), uuid4(), now, now),
                    )
                conn.rollback()
        finally:
            connections.close_all()
            database.drop()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_models_match_the_baseline_migration(self) -> None:
        call_command("makemigrations", "session_db", dry_run=True, check=True, verbosity=0)
