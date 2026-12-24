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

ControlPlaneTestDatabase.prepare(include_memory=True)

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
