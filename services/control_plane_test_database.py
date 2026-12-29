from __future__ import annotations

import atexit
import os
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

import psycopg
from django.conf import settings
from django.core.management import call_command
from django.db import connections
from psycopg import sql
from psycopg.conninfo import make_conninfo


class ControlPlaneTestDatabasePreparer:
    """Explicit, unique PostgreSQL test database for runtime/API integration tests."""

    RESERVED_DATABASE_NAMES = frozenset({"postgres", "template0", "template1"})

    def __init__(self) -> None:
        self._token = uuid4().hex
        self._owned_databases: set[str] = set()
        self._granted_databases: set[str] = set()
        atexit.register(self.cleanup)

    @property
    def memory_role(self) -> str:
        return f"cp_mcp_memory_{self._token[:12]}"

    @property
    def memory_role_password(self) -> str:
        return self._token[12:]

    def prepare(self, *, include_memory: bool = False) -> None:
        try:
            self._prepare(include_memory=include_memory)
        except BaseException:
            self.cleanup()
            raise

    def _is_reserved_database(self, name: str) -> bool:
        business_db = os.environ.get("POSTGRES_DB", "sextans")
        return name in self.RESERVED_DATABASE_NAMES or name == business_db

    def _prepare(self, *, include_memory: bool) -> None:
        connections.close_all()
        db = settings.DATABASES["default"]
        name = settings.DATABASES["default"]["TEST"]["NAME"]
        if not name or self._is_reserved_database(name):
            raise ValueError(
                f"Refusing to prepare reserved/default database {name!r} as a test database"
            )
        dsn = f"host={db['HOST']} port={db['PORT']} user={db['USER']} password={db['PASSWORD']}"
        with psycopg.connect(f"{dsn} dbname=postgres", autocommit=True) as conn:
            owned = name in self._owned_databases
            exists = (
                conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone()
                is not None
            )
            # Never DROP a pre-existing database this preparer did not create itself.
            if owned:
                conn.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
                )
            if owned or not exists:
                conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
                self._owned_databases.add(name)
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
        admin_dsn = (
            f"host={db['HOST']} port={db['PORT']} user={db['USER']} "
            f"password={db['PASSWORD']} dbname=postgres"
        )
        # Provision the NOLOGIN read role before alembic, matching initdb (migration 0002
        # requires mcp_memory_read whenever mcp_memory pre-exists on the cluster).
        # DuplicateObject suppression makes concurrent first-time creation on one cluster safe.
        with (
            psycopg.connect(admin_dsn, autocommit=True) as conn,
            suppress(psycopg.errors.DuplicateObject),
        ):
            conn.execute("CREATE ROLE mcp_memory_read NOLOGIN")
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            existing = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (self.memory_role,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                        sql.Identifier(self.memory_role),
                        sql.Literal(self.memory_role_password),
                    )
                )
        dsn = (
            f"host={db['HOST']} port={db['PORT']} dbname={db['NAME']} "
            f"user={db['USER']} password={db['PASSWORD']}"
        )
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS mcp_memory")
        env = dict(os.environ)
        env["MEMORY_DATABASE_URL"] = (
            f"postgresql://{db['USER']}:{db['PASSWORD']}@{db['HOST']}:{db['PORT']}/{db['NAME']}"
        )
        root = Path(__file__).parent / "mcp/memory"
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=root,
            env=env,
            check=True,
        )
        role_id = sql.Identifier(self.memory_role)
        self._granted_databases.add(db["NAME"])
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(
                sql.SQL("GRANT {} TO {} WITH INHERIT FALSE").format(
                    sql.Identifier("mcp_memory_read"), role_id
                )
            )
            conn.execute(
                sql.SQL("GRANT USAGE ON SCHEMA mcp_memory, session, identity TO {}").format(role_id)
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON session.session, identity.user TO {}").format(role_id)
            )
            conn.execute(
                sql.SQL(
                    "GRANT SELECT, INSERT, UPDATE ON "
                    "mcp_memory.hot_note_current, mcp_memory.hot_note_revision, "
                    "mcp_memory.memory_event TO {}"
                ).format(role_id)
            )
            conn.execute(
                sql.SQL("GRANT DELETE ON mcp_memory.hot_note_current TO {}").format(role_id)
            )
            conn.execute(
                sql.SQL("GRANT SELECT, INSERT ON mcp_memory.memory_index_revision TO {}").format(
                    role_id
                )
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON mcp_memory.memory_index_scoped TO {}").format(role_id)
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON session.raw_archive_record TO {}").format(role_id)
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON session.raw_archive_search_entry TO {}").format(role_id)
            )
            conn.execute("GRANT USAGE ON SCHEMA mcp_memory TO mcp_memory_read")
            conn.execute("GRANT SELECT ON mcp_memory.memory_index_scoped TO mcp_memory_read")
            # Migration 0002 sets memory_index_revision OWNER TO mcp_memory when that cluster
            # role exists; initdb makes mcp_memory the schema owner, so grant USAGE here too.
            conn.execute(
                "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_memory') "
                "THEN GRANT USAGE ON SCHEMA mcp_memory TO mcp_memory; END IF; END $$"
            )
            conn.execute(
                "GRANT SELECT ON mcp_memory.raw_archive_canonical_scoped TO mcp_memory_read"
            )
            conn.execute(
                "REVOKE ALL ON session.raw_archive_record, session.raw_archive_search_entry "
                "FROM mcp_memory_read"
            )

    def cleanup(self) -> None:
        owned_databases = [
            name
            for name in sorted(self._owned_databases)
            if not self._is_reserved_database(name)
        ]
        granted_databases = sorted(self._granted_databases - set(owned_databases))
        self._owned_databases.clear()
        self._granted_databases.clear()
        with suppress(Exception):
            connections.close_all()
        db = settings.DATABASES["default"]
        base_conninfo = make_conninfo(
            host=db["HOST"],
            port=db["PORT"],
            user=db["USER"],
            password=db["PASSWORD"],
        )
        admin_conninfo = make_conninfo(base_conninfo, dbname="postgres")
        for name in owned_databases:
            with (
                suppress(Exception),
                psycopg.connect(admin_conninfo, autocommit=True) as conn,
            ):
                conn.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
                )
        for name in granted_databases:
            conninfo = make_conninfo(base_conninfo, dbname=name)
            with suppress(Exception), psycopg.connect(conninfo, autocommit=True) as conn:
                conn.execute(
                    sql.SQL("DROP OWNED BY {}").format(sql.Identifier(self.memory_role))
                )
        with (
            suppress(Exception),
            psycopg.connect(admin_conninfo, autocommit=True) as conn,
        ):
            conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(self.memory_role)))


ControlPlaneTestDatabase = ControlPlaneTestDatabasePreparer()
