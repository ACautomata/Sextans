from __future__ import annotations

import os

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
os.environ.setdefault("DJANGO_DEBUG", "true")
os.environ.setdefault("POSTGRES_HOST", "127.0.0.1")
os.environ.setdefault("POSTGRES_PORT", "5432")
os.environ.setdefault("POSTGRES_DB", "sextans")
os.environ.setdefault("POSTGRES_USER", "postgres")
os.environ.setdefault("POSTGRES_PASSWORD", "postgres")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6379/0")
os.environ.setdefault("RATE_LIMIT_KEY_PREFIX", f"ratelimit:test:{os.getpid()}")
os.environ.setdefault("POSTGRES_TEST_DB", f"test_sextans_cp_{os.getpid()}")

import django  # noqa: E402

django.setup()

from services.control_plane_test_database import ControlPlaneTestDatabase  # noqa: E402

ControlPlaneTestDatabase.prepare()


class MemoryTestSchema:
    @staticmethod
    def prepare() -> None:
        import os
        import subprocess
        import sys

        import psycopg
        from django.conf import settings

        db = settings.DATABASES["default"]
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
        root = __import__("pathlib").Path(__file__).parents[2] / "mcp/memory"
        env = dict(os.environ)
        env["MEMORY_DATABASE_URL"] = (
            f"postgresql://{db['USER']}:{db['PASSWORD']}@{db['HOST']}:{db['PORT']}/{db['NAME']}"
        )
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=root, env=env, check=True
        )
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(
                "GRANT SELECT, INSERT, UPDATE ON "
                "mcp_memory.hot_note_current, mcp_memory.hot_note_revision, "
                "mcp_memory.memory_event TO mcp_memory_test"
            )
            conn.execute("GRANT DELETE ON mcp_memory.hot_note_current TO mcp_memory_test")


MemoryTestSchema.prepare()


class TestDatabase:
    """Provisions one PostgreSQL test database shared by the identity and session schemas."""

    def __init__(self) -> None:
        from django.conf import settings

        self._settings = settings
        self._name = settings.DATABASES["default"]["TEST"]["NAME"]

    def _dsn(self, database: str) -> str:
        db = self._settings.DATABASES["default"]
        return (
            f"host={db['HOST']} port={db['PORT']} dbname={database} "
            f"user={db['USER']} password={db['PASSWORD']}"
        )

    def create(self) -> None:
        import psycopg

        with psycopg.connect(self._dsn("postgres"), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self._name}" WITH (FORCE)')
            conn.execute(f'CREATE DATABASE "{self._name}"')
        with psycopg.connect(self._dsn(self._name), autocommit=True) as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS identity")
            conn.execute("CREATE SCHEMA IF NOT EXISTS session")

    def drop(self) -> None:
        import psycopg

        with psycopg.connect(self._dsn("postgres"), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self._name}" WITH (FORCE)')


@pytest.fixture(autouse=True)
def redis_client():
    import redis
    from django.conf import settings

    client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    prefix = settings.RATE_LIMIT_KEY_PREFIX
    for key in client.scan_iter(match=f"{prefix}:*"):
        client.delete(key)
    yield client
    for key in client.scan_iter(match=f"{prefix}:*"):
        client.delete(key)
    client.close()


@pytest.fixture(scope="session")
def django_db_setup(django_test_environment, django_db_blocker):
    # The physical test database is already created and migrated exactly once above.
    yield
