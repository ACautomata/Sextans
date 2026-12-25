from __future__ import annotations

import os
import subprocess
import sys

import pytest
from runtime_app.config import Settings
from runtime_app.main import RuntimeApplication
from sextans_common import LoggingSetup


def test_importing_main_does_not_read_env_or_configure_logging() -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"INTERNAL_JWT_SECRET", "ALLOW_DEV_DEFAULTS", "SERVICE_NAME"}
    }
    script = (
        "import logging\n"
        "import runtime_app.main as entry\n"
        "assert logging.getLogger().handlers == []\n"
        "assert callable(entry.main)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_main_factory_builds_app_from_environment() -> None:
    env = {
        **os.environ,
        "INTERNAL_JWT_SECRET": "factory-secret",
        "ALLOW_DEV_DEFAULTS": "true",
        "LLM_PROVIDER": "scripted",
    }
    script = (
        "import runtime_app.main as entry\n"
        "app = entry.main()\n"
        "assert app.title == 'Sextans Agent Runtime'\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


async def test_lifespan_configures_logging_on_startup(monkeypatch) -> None:
    configured: list[str] = []
    monkeypatch.setattr(
        LoggingSetup,
        "configure_from_env",
        classmethod(lambda cls, default_service: configured.append(default_service)),
    )
    settings = Settings.from_env(
        {
            "INTERNAL_JWT_SECRET": "injected-secret",
            "ALLOW_DEV_DEFAULTS": "true",
            "LLM_PROVIDER": "scripted",
        }
    )
    runtime = RuntimeApplication(settings=settings)

    def stop_startup() -> None:
        raise RuntimeError("stop startup")

    monkeypatch.setattr(runtime, "_ensure_llm_provider", stop_startup)
    with pytest.raises(RuntimeError, match="stop startup"):
        async with runtime.lifespan(runtime.app):
            pass
    assert configured == ["agent-runtime"]


async def test_lifespan_closes_open_pools_when_later_startup_fails(monkeypatch) -> None:
    import runtime_app.main as entry

    closed: list[str] = []
    pool_options: list[dict] = []

    class RecordingPool(entry.AsyncConnectionPool):
        def __init__(self, conninfo: str, **kwargs) -> None:
            pool_options.append(kwargs)
            self.kind = (
                "archive"
                if kwargs.get("kwargs", {}).get("row_factory") is None
                else "checkpoint"
            )

        async def open(self) -> None:
            return None

        async def close(self) -> None:
            closed.append(self.kind)

    class FakeConnection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def execute(self, *args):
            return None

    class FakeCheckpointer:
        def __init__(self, pool) -> None:
            pass

        async def setup(self) -> None:
            return None

    class FakeStore:
        def __init__(self, pool) -> None:
            pass

        async def setup(self) -> None:
            return None

    monkeypatch.setattr(entry, "AsyncConnectionPool", RecordingPool)
    async def connect(*args, **kwargs):
        return FakeConnection()

    monkeypatch.setattr(entry.psycopg.AsyncConnection, "connect", connect)
    monkeypatch.setattr(entry, "AsyncPostgresSaver", FakeCheckpointer)
    monkeypatch.setattr(entry, "PostgresOperationStore", FakeStore)
    monkeypatch.setattr(entry, "PostgresDeclarationReceiptStore", FakeStore)
    monkeypatch.setattr(entry.MinioArchiveObjectStore, "__init__", lambda self, *args: None)
    runtime = RuntimeApplication()
    provider = type("Provider", (), {"validate_startup": lambda self: _noop()})()
    monkeypatch.setattr(runtime, "_ensure_llm_provider", lambda: provider)

    def fail_archive(*args, **kwargs):
        raise RuntimeError("archive startup failed")

    monkeypatch.setattr(entry, "PostgresArchiveRecorder", fail_archive)
    monkeypatch.setattr(runtime, "aclose_llm", _noop)

    with pytest.raises(RuntimeError, match="archive startup failed"):
        async with runtime.lifespan(runtime.app):
            pass

    assert closed == ["archive", "checkpoint"]
    assert len(pool_options) == 2
    for options in pool_options:
        assert options["check"] is entry.AsyncConnectionPool.check_connection
        assert options["max_idle"] == 30


async def _noop(*args, **kwargs) -> None:
    return None
