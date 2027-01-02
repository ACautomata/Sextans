from __future__ import annotations

import os
import subprocess
import sys

import pytest
import runtime.app.main as entry
from runtime.app.config import Settings
from runtime.app.main import RuntimeApplication
from sextans.common import LoggingSetup


class ConnectionPoolRecorder:
    """Records pool construction options and close order across the runtime lifespan."""

    def __init__(self) -> None:
        self.closed: list[str] = []
        self.options: list[dict] = []


class RecordingPool:
    """Connection pool double that records its kind and lifecycle calls."""

    @staticmethod
    def check_connection(connection) -> None:
        return None

    def __init__(self, conninfo: str, recorder: ConnectionPoolRecorder, **kwargs) -> None:
        recorder.options.append(kwargs)
        self._recorder = recorder
        self.kind = (
            "archive" if kwargs.get("kwargs", {}).get("row_factory") is None else "checkpoint"
        )

    def connection(self) -> FakeConnection:
        return FakeConnection()

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        self._recorder.closed.append(self.kind)


class RecordingPoolFactory:
    """Callable stand-in for the runtime's AsyncConnectionPool bound to one recorder."""

    def __init__(self, recorder: ConnectionPoolRecorder) -> None:
        self._recorder = recorder
        self.check_connection = RecordingPool.check_connection

    def __call__(self, conninfo: str, **kwargs) -> RecordingPool:
        return RecordingPool(conninfo, self._recorder, **kwargs)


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


class FakeMemoryMigrator:
    def __init__(self, pool) -> None:
        pass

    async def migrate(self) -> list[int]:
        return [1]


class StartupValidatingProvider:
    async def validate_startup(self) -> None:
        return None


class TestRuntimeEntrypoint:
    def test_importing_main_does_not_read_env_or_configure_logging(self) -> None:
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"INTERNAL_JWT_SECRET", "ALLOW_DEV_DEFAULTS", "SERVICE_NAME"}
        }
        script = (
            "import logging\n"
            "import runtime.app.main as entry\n"
            "assert logging.getLogger().handlers == []\n"
            "assert callable(entry.main)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr

    def test_main_factory_builds_app_from_environment(self) -> None:
        env = {
            **os.environ,
            "INTERNAL_JWT_SECRET": "factory-secret",
            "ALLOW_DEV_DEFAULTS": "true",
            "LLM_PROVIDER": "scripted",
        }
        script = (
            "import runtime.app.main as entry\n"
            "app = entry.main()\n"
            "assert app.title == 'Sextans Agent Runtime'\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr

    async def test_lifespan_configures_logging_on_startup(self, monkeypatch) -> None:
        configured: list[str] = []
        monkeypatch.setattr(
            LoggingSetup,
            "configure_from_env",
            lambda default_service: configured.append(default_service),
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

    async def test_lifespan_closes_open_pools_when_later_startup_fails(self, monkeypatch) -> None:

        recorder = ConnectionPoolRecorder()
        monkeypatch.setattr(entry, "AsyncConnectionPool", RecordingPoolFactory(recorder))

        async def connect(*args, **kwargs):
            return FakeConnection()

        monkeypatch.setattr(entry.psycopg.AsyncConnection, "connect", connect)
        monkeypatch.setattr(entry, "AsyncPostgresSaver", FakeCheckpointer)
        monkeypatch.setattr(entry, "PostgresOperationStore", FakeStore)
        monkeypatch.setattr(entry, "PostgresDeclarationReceiptStore", FakeStore)
        monkeypatch.setattr(entry, "PostgresProjectionRepository", FakeStore)
        monkeypatch.setattr(entry, "PostgresMemoryMigrator", FakeMemoryMigrator)
        monkeypatch.setattr(entry.MinioArchiveObjectStore, "__init__", lambda self, *args: None)
        runtime = RuntimeApplication()
        provider = StartupValidatingProvider()
        monkeypatch.setattr(runtime, "_ensure_llm_provider", lambda: provider)

        def fail_archive(*args, **kwargs):
            raise RuntimeError("archive startup failed")

        monkeypatch.setattr(entry, "PostgresArchiveRecorder", fail_archive)
        monkeypatch.setattr(runtime, "aclose_llm", self._noop)

        with pytest.raises(RuntimeError, match="archive startup failed"):
            async with runtime.lifespan(runtime.app):
                pass

        assert recorder.closed == ["archive", "checkpoint"]
        assert len(recorder.options) == 2
        for options in recorder.options:
            assert options["check"] is entry.AsyncConnectionPool.check_connection
            assert options["max_idle"] == 30

    async def _noop(self, *args, **kwargs) -> None:
        return None
