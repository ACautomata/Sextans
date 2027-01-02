from __future__ import annotations

import atexit
import os
from contextlib import suppress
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
        atexit.register(self.cleanup)

    def prepare(self) -> None:
        try:
            self._prepare()
        except BaseException:
            self.cleanup()
            raise

    def _is_reserved_database(self, name: str) -> bool:
        business_db = os.environ.get("POSTGRES_DB", "sextans")
        return name in self.RESERVED_DATABASE_NAMES or name == business_db

    def _prepare(self) -> None:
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

    def _provision_initdb_roles(self, dsn: str) -> None:
        # CI service containers do not run deploy/compose/initdb: create the shared
        # initdb roles before migrations so IF EXISTS role grants apply. Never drop or
        # alter pre-existing roles.
        role_statements = (
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE "
            "rolname = 'agent_runtime') THEN CREATE ROLE agent_runtime LOGIN; "
            "END IF; END $$",
        )
        with psycopg.connect(f"{dsn} dbname=postgres", autocommit=True) as conn:
            for statement in role_statements:
                with suppress(psycopg.errors.DuplicateObject):
                    conn.execute(statement)

    def cleanup(self) -> None:
        owned_databases = [
            name
            for name in sorted(self._owned_databases)
            if not self._is_reserved_database(name)
        ]
        self._owned_databases.clear()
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


ControlPlaneTestDatabase = ControlPlaneTestDatabasePreparer()
