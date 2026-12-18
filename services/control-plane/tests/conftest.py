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


@pytest.fixture(scope="session")
def django_db_setup(django_test_environment, django_db_blocker):
    from django.core.management import call_command
    from django.db import connections
    from django.test.utils import setup_databases, teardown_databases

    database = TestDatabase()
    database.create()
    with django_db_blocker.unblock():
        old_config = setup_databases(verbosity=0, interactive=False, keepdb=True)
        call_command("migrate", database="session", verbosity=0, interactive=False)
    yield
    with django_db_blocker.unblock():
        connections.close_all()
        try:
            teardown_databases(old_config, verbosity=0)
        finally:
            connections.close_all()
            database.drop()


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
