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
