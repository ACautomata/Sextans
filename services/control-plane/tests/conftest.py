from __future__ import annotations

import os

import django
import psycopg
import pytest
import redis
from django.conf import settings

from services.control_plane_test_database import ControlPlaneTestDatabase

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

django.setup()

ControlPlaneTestDatabase.prepare(include_memory=True)


class TestDatabase:
    """Provisions one PostgreSQL test database shared by the identity and session schemas."""

    def __init__(self) -> None:
        self._settings = settings
        self._name = settings.DATABASES["default"]["TEST"]["NAME"]

    def _dsn(self, database: str) -> str:
        db = self._settings.DATABASES["default"]
        return (
            f"host={db['HOST']} port={db['PORT']} dbname={database} "
            f"user={db['USER']} password={db['PASSWORD']}"
        )

    def create(self) -> None:
        with psycopg.connect(self._dsn("postgres"), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self._name}" WITH (FORCE)')
            conn.execute(f'CREATE DATABASE "{self._name}"')
        with psycopg.connect(self._dsn(self._name), autocommit=True) as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS identity")
            conn.execute("CREATE SCHEMA IF NOT EXISTS session")

    def drop(self) -> None:
        with psycopg.connect(self._dsn("postgres"), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self._name}" WITH (FORCE)')


class Fixtures:
    @pytest.fixture(autouse=True)
    def redis_client(self):
        client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
        prefix = settings.RATE_LIMIT_KEY_PREFIX
        for key in client.scan_iter(match=f"{prefix}:*"):
            client.delete(key)
        yield client
        for key in client.scan_iter(match=f"{prefix}:*"):
            client.delete(key)
        client.close()

    @pytest.fixture(scope="session")
    @classmethod
    def django_db_setup(cls, django_test_environment, django_db_blocker):
        # The physical test database is already created and migrated exactly once above.
        yield


_fixtures = Fixtures()
redis_client = _fixtures.redis_client
django_db_setup = _fixtures.django_db_setup
