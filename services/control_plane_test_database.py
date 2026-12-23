from __future__ import annotations

from django.conf import settings
from django.core.management import call_command


class ControlPlaneTestDatabase:
    """Explicit, unique PostgreSQL test database for runtime/API integration tests."""

    @staticmethod
    def prepare() -> None:
        import psycopg
        from django.db import connections

        connections.close_all()
        db = settings.DATABASES["default"]
        name = settings.DATABASES["default"]["TEST"]["NAME"]
        dsn = f"host={db['HOST']} port={db['PORT']} user={db['USER']} password={db['PASSWORD']}"
        with psycopg.connect(f"{dsn} dbname=postgres", autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            conn.execute(f'CREATE DATABASE "{name}"')
        with psycopg.connect(f"{dsn} dbname={name}", autocommit=True) as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS identity")
            conn.execute("CREATE SCHEMA IF NOT EXISTS session")
        connections.close_all()
        for connection in settings.DATABASES.values():
            connection["NAME"] = name
            connection["TEST"]["NAME"] = name
        call_command("migrate", database="default", verbosity=0, interactive=False)
        call_command("migrate", database="session", verbosity=0, interactive=False)
