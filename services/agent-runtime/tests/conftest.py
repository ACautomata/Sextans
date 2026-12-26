from __future__ import annotations

import os

os.environ.setdefault("INTERNAL_JWT_SECRET", "test-internal-jwt-secret")
os.environ.setdefault("ALLOW_DEV_DEFAULTS", "true")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
os.environ.setdefault("DJANGO_DEBUG", "true")
os.environ.setdefault("POSTGRES_HOST", "127.0.0.1")
os.environ.setdefault("POSTGRES_PORT", "5432")
os.environ.setdefault("POSTGRES_DB", "sextans")
os.environ.setdefault("POSTGRES_USER", "postgres")
os.environ.setdefault("POSTGRES_PASSWORD", "postgres")
os.environ.setdefault("POSTGRES_TEST_DB", f"test_sextans_runtime_{os.getpid()}")
os.environ.setdefault("DATABASE_URL", "postgresql://postgres:postgres@127.0.0.1:5432/sextans")

import sys  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).parents[2] / "mcp/memory/tests"))

import django  # noqa: E402

django.setup()

from services.control_plane_test_database import ControlPlaneTestDatabase  # noqa: E402

ControlPlaneTestDatabase.prepare(include_memory=True)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def raw_archive_object_store():
    from adapter.storage.archive import InMemoryRawObjectStore
    from django.conf import settings

    settings.RAW_ARCHIVE_STORE = InMemoryRawObjectStore()
    yield
    if hasattr(settings, "RAW_ARCHIVE_STORE"):
        del settings.RAW_ARCHIVE_STORE


@pytest.fixture(autouse=True)
def archive_database_access(django_db_blocker):
    with django_db_blocker.unblock():
        yield


@pytest.fixture(autouse=True)
def default_memory_archive(monkeypatch):
    from runtime_app.archive import InMemoryArchiveRecorder
    from runtime_app.graph import ReActGraph
    from runtime_app.runner import RunOrchestrator

    graph_init = ReActGraph.__init__
    runner_init = RunOrchestrator.__init__

    def graph_with_archive(self, llm, tools=None, checkpointer=None, **kwargs):
        kwargs.setdefault("archive", InMemoryArchiveRecorder())
        graph_init(self, llm, tools, checkpointer, **kwargs)

    def runner_with_archive(self, graph, events, *args, **kwargs):
        kwargs.setdefault("archive", InMemoryArchiveRecorder())
        runner_init(self, graph, events, *args, **kwargs)

    monkeypatch.setattr(ReActGraph, "__init__", graph_with_archive)
    monkeypatch.setattr(RunOrchestrator, "__init__", runner_with_archive)


@pytest.fixture(scope="session")
def django_db_setup(django_test_environment, django_db_blocker):
    # The physical test database was prepared by ControlPlaneTestDatabase above.
    yield
