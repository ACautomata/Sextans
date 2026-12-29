from __future__ import annotations

import os
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

import psycopg
from django.conf import settings
from django.core.management import call_command
from django.db import connections


class ControlPlaneTestDatabasePreparer:
    """Explicit, unique PostgreSQL test database for runtime/API integration tests."""

    def prepare(self, *, include_memory: bool = False) -> None:
        connections.close_all()
        db = settings.DATABASES["default"]
        name = settings.DATABASES["default"]["TEST"]["NAME"]
        dsn = f"host={db['HOST']} port={db['PORT']} user={db['USER']} password={db['PASSWORD']}"
        with psycopg.connect(f"{dsn} dbname=postgres", autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            conn.execute(f'CREATE DATABASE "{name}"')
        self._provision_initdb_roles(dsn)
        with psycopg.connect(f"{dsn} dbname={name}", autocommit=True) as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS identity")
            conn.execute("CREATE SCHEMA IF NOT EXISTS session")
        connections.close_all()
        for connection in settings.DATABASES.values():
            connection["NAME"] = name
            connection["TEST"]["NAME"] = name
        call_command("migrate", database="default", verbosity=0, interactive=False)
        call_command("migrate", database="session", verbosity=0, interactive=False)
        if include_memory:
            self.prepare_memory()

    def _provision_initdb_roles(self, dsn: str) -> None:
        # CI service containers do not run deploy/compose/initdb: create the shared
        # initdb roles before migrations so IF EXISTS role grants apply. Never drop or
        # alter pre-existing roles; schema/table grants below stay scoped to this database.
        role_statements = (
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE "
            "rolname = 'agent_runtime') THEN CREATE ROLE agent_runtime LOGIN; "
            "END IF; END $$",
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE "
            "rolname = 'mcp_memory') THEN CREATE ROLE mcp_memory LOGIN; "
            "END IF; END $$",
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE "
            "rolname = 'mcp_memory_read') THEN CREATE ROLE mcp_memory_read NOLOGIN; "
            "END IF; END $$",
        )
        with psycopg.connect(f"{dsn} dbname=postgres", autocommit=True) as conn:
            for statement in role_statements:
                with suppress(psycopg.errors.DuplicateObject):
                    conn.execute(statement)

    def prepare_memory(self) -> None:
        db = settings.DATABASES["default"]
        env = dict(os.environ)
        env["MEMORY_DATABASE_URL"] = (
            f"postgresql://{db['USER']}:{db['PASSWORD']}@{db['HOST']}:{db['PORT']}/{db['NAME']}"
        )
        dsn = (
            f"host={db['HOST']} port={db['PORT']} dbname={db['NAME']} "
            f"user={db['USER']} password={db['PASSWORD']}"
        )
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS mcp_memory")
            conn.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE "
                "rolname = 'mcp_memory_test') THEN CREATE ROLE mcp_memory_test "
                "LOGIN PASSWORD 'mcp_memory_test'; END IF; END $$"
            )
            conn.execute("GRANT USAGE ON SCHEMA mcp_memory, session, identity TO mcp_memory_test")
            conn.execute("GRANT SELECT ON session.session, identity.user TO mcp_memory_test")
        root = Path(__file__).parent / "mcp/memory"
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=root,
            env=env,
            check=True,
        )
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(
                "GRANT SELECT, INSERT, UPDATE ON "
                "mcp_memory.hot_note_current, mcp_memory.hot_note_revision, "
                "mcp_memory.memory_event TO mcp_memory_test"
            )
            conn.execute("GRANT DELETE ON mcp_memory.hot_note_current TO mcp_memory_test")
            conn.execute(
                "GRANT SELECT, INSERT ON mcp_memory.memory_index_revision TO mcp_memory_test"
            )
            conn.execute("GRANT SELECT ON mcp_memory.memory_index_scoped TO mcp_memory_test")
            conn.execute("GRANT SELECT ON session.raw_archive_record TO mcp_memory_test")
            conn.execute("GRANT SELECT ON session.raw_archive_search_entry TO mcp_memory_test")
            conn.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE "
                "rolname = 'mcp_memory_read') THEN CREATE ROLE mcp_memory_read NOLOGIN; "
                "END IF; END $$"
            )
            conn.execute("GRANT USAGE ON SCHEMA mcp_memory TO mcp_memory_read")
            conn.execute("GRANT SELECT ON mcp_memory.memory_index_scoped TO mcp_memory_read")
            conn.execute(
                "GRANT SELECT ON mcp_memory.raw_archive_canonical_scoped TO mcp_memory_read"
            )
            conn.execute(
                "REVOKE ALL ON session.raw_archive_record, session.raw_archive_search_entry "
                "FROM mcp_memory_read"
            )
            conn.execute("GRANT mcp_memory_read TO mcp_memory_test WITH INHERIT FALSE")


ControlPlaneTestDatabase = ControlPlaneTestDatabasePreparer()
