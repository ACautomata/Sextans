from __future__ import annotations

import ast
import asyncio
import hashlib
from contextlib import suppress
from pathlib import Path

import pytest
from runtime.app.config import Settings
from runtime.app.main import RuntimeApplication
from runtime.app.sandbox.gvisor import GvisorSandboxProvider
from runtime.app.sandbox.microsandbox import MicrosandboxSandboxProvider
from runtime.app.sandbox.model import (
    DEFAULT_TIMEOUT_SECONDS,
    CommandLimits,
    CommandResult,
    DraftSandboxConfig,
    SandboxScope,
)
from runtime.app.sandbox.use_case import DraftSandboxService


class ReaperSandboxProvider:
    def __init__(self) -> None:
        self.destroy_calls: list[str] = []
        self.exec_calls: list[str] = []

    async def exec(
        self, workspace_id: str, command: str, limits: CommandLimits
    ) -> CommandResult:
        self.exec_calls.append(command)
        return CommandResult(
            exit_code=0,
            stdout="ok",
            stderr="",
            stdout_sha256="a" * 64,
            stderr_sha256="b" * 64,
            duration_ms=1,
            image_digest="img",
            environment_lock_hash="env",
            runtime_version="rt",
            limits=limits,
        )

    async def write_file(self, workspace_id: str, path: str, content: bytes) -> None:
        return None

    async def read_file(self, workspace_id: str, path: str) -> bytes:
        return b""

    async def destroy_workspace(self, workspace_id: str) -> None:
        self.destroy_calls.append(workspace_id)


class EnvFactory:
    def env(self, tmp_path: Path) -> dict[str, str]:
        return {
            "ALLOW_DEV_DEFAULTS": "true",
            "INTERNAL_JWT_SECRET": "test-secret",
            "DRAFT_GVISOR_RUNSC_SHA256": "a" * 64,
        }


class TestSandboxSettings:
    def test_defaults_and_compose_alignment(self, tmp_path: Path) -> None:
        settings = Settings.from_env(EnvFactory().env(tmp_path))
        assert settings.draft_sandbox_provider == "microsandbox"
        assert settings.draft_sandbox_ttl_seconds == 24 * 60 * 60
        assert settings.draft_sandbox_background_seconds == 120
        assert settings.draft_sandbox_image == "sextans-numerics:0.1.0"
        config = settings.draft_sandbox_config()
        assert isinstance(config, DraftSandboxConfig)
        assert config.ttl_seconds == 24 * 60 * 60
        assert config.default_timeout_seconds == DEFAULT_TIMEOUT_SECONDS
        assert config.background_hard_seconds == 120

    def test_from_env_custom_sandbox_values(self, tmp_path: Path) -> None:
        env = {
            **EnvFactory().env(tmp_path),
            "SEXTANS_VERSION": "0.2.0",
            "DRAFT_SANDBOX_PROVIDER": "gvisor",
            "DRAFT_SANDBOX_TTL_SECONDS": "3600",
            "DRAFT_SANDBOX_BACKGROUND_SECONDS": "90",
            "DRAFT_GVISOR_RUNSC_PATH": "/opt/runsc",
            "DRAFT_GVISOR_TEMPLATE_ROOTFS": "/opt/rootfs",
            "DRAFT_GVISOR_BUNDLE_ROOT": "/srv/sandbox",
        }
        settings = Settings.from_env(env)
        assert settings.draft_sandbox_provider == "gvisor"
        assert settings.draft_sandbox_image == "sextans-numerics:0.2.0"
        assert settings.draft_sandbox_ttl_seconds == 3600.0
        assert settings.draft_sandbox_config().background_hard_seconds == 90
        assert settings.draft_gvisor_runsc_path == "/opt/runsc"
        assert settings.draft_gvisor_template_rootfs == "/opt/rootfs"

    def test_invalid_provider_or_budget_fails_fast(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            Settings.from_env(
                {**EnvFactory().env(tmp_path), "DRAFT_SANDBOX_PROVIDER": "docker"}
            )
        with pytest.raises(ValueError):
            Settings.from_env(
                {
                    **EnvFactory().env(tmp_path),
                    "DRAFT_SANDBOX_PROVIDER": "gvisor",
                    "DRAFT_GVISOR_RUNSC_SHA256": "",
                }
            )
        with pytest.raises(ValueError):
            Settings.from_env(
                {**EnvFactory().env(tmp_path), "DRAFT_SANDBOX_BACKGROUND_SECONDS": "121"}
            )
        with pytest.raises(ValueError):
            Settings.from_env(
                {**EnvFactory().env(tmp_path), "DRAFT_SANDBOX_TTL_SECONDS": "0"}
            )

    def test_bash_is_never_registered_as_mcp_server(self, tmp_path: Path) -> None:
        settings = Settings.from_env(EnvFactory().env(tmp_path))
        names = {server.name for server in settings.mcp_server_configs()}
        assert "sandbox-bash" not in names
        assert "Bash" not in names


class TestSandboxCompositionRoot:
    def test_build_sandbox_provider_microsandbox_explicit(self, tmp_path: Path) -> None:
        settings = Settings.from_env(EnvFactory().env(tmp_path))
        app = RuntimeApplication(settings)
        provider = app.build_sandbox_provider()
        assert isinstance(provider, MicrosandboxSandboxProvider)
        service = app.build_sandbox_service()
        assert isinstance(service, DraftSandboxService)

    def test_build_sandbox_provider_gvisor_verified_and_no_fallback(
        self, tmp_path: Path
    ) -> None:
        runsc = tmp_path / "runsc"
        payload = b"pinned-runsc"
        runsc.write_bytes(payload)
        runsc.chmod(0o755)
        rootfs = tmp_path / "rootfs"
        rootfs.mkdir()
        env = {
            **EnvFactory().env(tmp_path),
            "DRAFT_SANDBOX_PROVIDER": "gvisor",
            "DRAFT_GVISOR_RUNSC_PATH": str(runsc),
            "DRAFT_GVISOR_RUNSC_SHA256": hashlib.sha256(payload).hexdigest(),
            "DRAFT_GVISOR_TEMPLATE_ROOTFS": str(rootfs),
            "DRAFT_GVISOR_BUNDLE_ROOT": str(tmp_path / "bundles"),
        }
        settings = Settings.from_env(env)
        app = RuntimeApplication(settings)
        provider = app.build_sandbox_provider()
        assert isinstance(provider, GvisorSandboxProvider)

        bad_env = {**env, "DRAFT_GVISOR_RUNSC_SHA256": "b" * 64}
        bad_app = RuntimeApplication(Settings.from_env(bad_env))
        with pytest.raises(ValueError):
            bad_app.build_sandbox_provider()

    def test_unknown_provider_never_silently_falls_back(self, tmp_path: Path) -> None:
        settings = Settings.from_env(EnvFactory().env(tmp_path))
        object.__setattr__(settings, "draft_sandbox_provider", "unknown-backend")
        app = RuntimeApplication(settings)
        with pytest.raises(ValueError):
            app.build_sandbox_provider()

    def test_main_py_ast_explicit_imports_and_bash_wiring(self) -> None:
        source = Path("services/agent-runtime/runtime/app/main.py").read_text()
        tree = ast.parse(source)
        top_modules: list[str] = []
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module:
                top_modules.append(node.module)
            assert not isinstance(node, ast.Try), "module top level must not guard imports"
        assert "runtime.app.sandbox.microsandbox" in top_modules
        assert "runtime.app.sandbox.gvisor" in top_modules
        assert "runtime.app.sandbox.invoker" in top_modules
        assert '"Bash": SandboxBashInvoker(' in source
        assert "build_sandbox_service" in source
        assert "draft_sandbox_reaper_task" in source

    async def test_ttl_reaper_loop_destroys_expired_workspaces(self) -> None:
        provider = ReaperSandboxProvider()
        config = DraftSandboxConfig(ttl_seconds=0.05)
        service = DraftSandboxService(provider, config)
        settings = Settings.from_env(
            {
                "ALLOW_DEV_DEFAULTS": "true",
                "INTERNAL_JWT_SECRET": "test-secret",
                "DRAFT_SANDBOX_TTL_SECONDS": "0.05",
            }
        )
        object.__setattr__(
            settings, "draft_sandbox_reap_interval_seconds", 0.03
        )
        app = RuntimeApplication(settings)
        scope = SandboxScope(tenant_id="t1", session_id="s1")
        await service.run_command(scope, "echo hi")
        task = asyncio.create_task(app.draft_sandbox_reaper_loop(service))
        try:
            await asyncio.sleep(0.25)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        assert provider.destroy_calls == [scope.workspace_id()]
