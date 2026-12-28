from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from runtime.app.sandbox.model import (
    CommandLimits,
    CommandResult,
    DraftSandboxConfig,
    SandboxScope,
    WorkspacePath,
)
from runtime.app.sandbox.repository import SandboxProvider
from runtime.app.sandbox.use_case import DraftSandboxService


class MutableClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class InMemorySandboxProvider:
    """SandboxProvider double simulating isolated per-workspace files and commands."""

    def __init__(self) -> None:
        self.files: dict[str, dict[str, bytes]] = {}
        self.exec_calls: list[tuple[str, str, CommandLimits]] = []
        self.write_calls: list[tuple[str, str, bytes]] = []
        self.read_calls: list[tuple[str, str]] = []
        self.destroy_calls: list[str] = []
        self.next_result: CommandResult | None = None

    @property
    def exec_count(self) -> int:
        return len(self.exec_calls)

    async def exec(
        self, workspace_id: str, command: str, limits: CommandLimits
    ) -> CommandResult:
        self.exec_calls.append((workspace_id, command, limits))
        files = self.files.setdefault(workspace_id, {})
        if self.next_result is not None:
            return self.next_result
        if command.startswith("create:"):
            content = command.removeprefix("create:").encode("utf-8")
            files["draft.py"] = content
            return self._result(
                exit_code=0,
                stdout=b"written\n",
                limits=limits,
                files=files,
            )
        if command == "read":
            if "draft.py" not in files:
                return self._result(
                    exit_code=1, stdout=b"", stderr=b"missing\n", limits=limits, files=files
                )
            data = files["draft.py"]
            return self._result(
                exit_code=0, stdout=data, limits=limits, files=files
            )
        if command.startswith("fail"):
            return self._result(
                exit_code=3, stdout=b"partial\n", stderr=b"boom\n", limits=limits, files=files
            )
        return self._result(exit_code=0, stdout=b"ok\n", limits=limits, files=files)

    def _result(
        self,
        *,
        exit_code: int | None,
        stdout: bytes,
        limits: CommandLimits,
        files: dict[str, bytes],
        stderr: bytes = b"",
        timed_out: bool = False,
        signal: int | None = None,
    ) -> CommandResult:
        return CommandResult(
            exit_code=exit_code,
            signal=signal,
            timed_out=timed_out,
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
            stdout_sha256=hashlib.sha256(stdout).hexdigest(),
            stderr_sha256=hashlib.sha256(stderr).hexdigest(),
            duration_ms=17,
            image_digest="sha256:image-digest",
            environment_lock_hash="env-lock-hash",
            runtime_version="test-runtime-1",
            limits=limits,
            file_hashes={
                name: hashlib.sha256(content).hexdigest()
                for name, content in sorted(files.items())
            },
        )

    async def write_file(self, workspace_id: str, path: str, content: bytes) -> None:
        self.write_calls.append((workspace_id, path, content))
        self.files.setdefault(workspace_id, {})[path] = content

    async def read_file(self, workspace_id: str, path: str) -> bytes:
        self.read_calls.append((workspace_id, path))
        return self.files[workspace_id][path]

    async def destroy_workspace(self, workspace_id: str) -> None:
        self.destroy_calls.append(workspace_id)
        self.files.pop(workspace_id, None)


class TestSandboxScope:
    def test_main_workspace_derives_from_tenant_and_session_only(self) -> None:
        a1 = SandboxScope(tenant_id="t1", session_id="s1")
        a2 = SandboxScope(tenant_id="t1", session_id="s1", actor_id="main")
        b_session = SandboxScope(tenant_id="t1", session_id="s2")
        b_tenant = SandboxScope(tenant_id="t2", session_id="s1")
        assert a1.workspace_id() == a2.workspace_id()
        assert a1.workspace_id() != b_session.workspace_id()
        assert a1.workspace_id() != b_tenant.workspace_id()
        assert len(a1.workspace_id()) <= 64
        assert a1.workspace_id().startswith("ws-")
        assert all(ch in "0123456789abcdef" for ch in a1.workspace_id()[3:])

    def test_collaborator_workspace_includes_actor_and_execution_scope(self) -> None:
        base = SandboxScope(
            tenant_id="t1",
            session_id="s1",
            actor_kind="teammate",
            actor_id="tm-1",
            execution_id="exec-1",
        )
        other_actor = replace(base, actor_id="tm-2")
        other_exec = replace(base, execution_id="exec-2")
        main_same_session = SandboxScope(tenant_id="t1", session_id="s1")
        assert base.workspace_id() != other_actor.workspace_id()
        assert base.workspace_id() != other_exec.workspace_id()
        assert base.workspace_id() != main_same_session.workspace_id()
        assert replace(base).workspace_id() == base.workspace_id()

    def test_blank_tenant_or_session_rejected(self) -> None:
        with pytest.raises(ValueError):
            SandboxScope(tenant_id=" ", session_id="s1")
        with pytest.raises(ValueError):
            SandboxScope(tenant_id="t1", session_id="")


class TestWorkspacePath:
    def test_accepts_clean_relative_paths(self) -> None:
        assert WorkspacePath("draft.py").value == "draft.py"
        assert WorkspacePath("sub//dir/draft.py").value == "sub/dir/draft.py"
        assert WorkspacePath(".", allow_dot=True).value == "."

    @pytest.mark.parametrize(
        "bad",
        ["/etc/passwd", "../secret.py", "a/../../b.py", "", "  ", "a\x00b.py", "C:\\x"],
    )
    def test_rejects_absolute_and_traversal_paths(self, bad: str) -> None:
        with pytest.raises(ValueError):
            WorkspacePath(bad)


class TestCommandLimits:
    def test_defaults_follow_security_baseline(self) -> None:
        limits = CommandLimits()
        assert limits.max_stdout_bytes == 65536
        assert limits.max_stderr_bytes == 65536
        assert limits.walltime_seconds == 60
        assert limits.cpu_seconds > 0
        assert limits.memory_bytes > 0
        assert limits.max_processes > 0
        assert limits.max_file_bytes > 0
        assert limits.disk_quota_bytes > 0
        assert limits.inode_quota > 0
        data = limits.to_dict()
        assert data["walltime_seconds"] == 60
        assert data["max_stdout_bytes"] == 65536

    @pytest.mark.parametrize(
        "changes",
        [
            {"walltime_seconds": 0},
            {"walltime_seconds": 121},
            {"walltime_seconds": True},
            {"cpu_seconds": 0},
            {"memory_bytes": -1},
            {"max_processes": 0},
            {"max_stdout_bytes": 0},
            {"workdir": "/etc"},
            {"workdir": "../escape"},
            {"background_hard_seconds": 121},
        ],
    )
    def test_rejects_out_of_bounds_limits(self, changes: dict[str, Any]) -> None:
        with pytest.raises(ValueError):
            CommandLimits(**changes)


class TestDraftSandboxService:
    def make_service(
        self,
        provider: SandboxProvider | None = None,
        *,
        config: DraftSandboxConfig | None = None,
        clock: Callable[[], float] | None = None,
    ) -> tuple[DraftSandboxService, InMemorySandboxProvider, MutableClock]:
        fake = (
            provider
            if isinstance(provider, InMemorySandboxProvider)
            else InMemorySandboxProvider()
        )
        tick = clock if isinstance(clock, MutableClock) else MutableClock()
        service = DraftSandboxService(
            provider=fake, config=config, clock=tick
        )
        return service, fake, tick

    async def test_success_result_shape_is_exploratory_and_never_pending(self) -> None:
        service, fake, _ = self.make_service()
        scope = SandboxScope(tenant_id="t1", session_id="s1")
        result = await service.run_command(scope, "create:print('hi')", timeout=45)
        assert result["ok"] is True
        assert result["kind"] == "draft_smoke"
        assert result["exploratory"] is True
        assert result["timed_out"] is False
        assert result["exit_code"] == 0
        assert result["stdout"] == "written\n"
        assert result["stdout_sha256"] == hashlib.sha256(b"written\n").hexdigest()
        assert result["duration_ms"] == 17
        assert result["image_digest"] == "sha256:image-digest"
        assert result["environment_lock_hash"] == "env-lock-hash"
        assert result["limits"]["walltime_seconds"] == 45
        assert result["limits"]["max_stdout_bytes"] == 65536
        assert "draft.py" in result["file_diff"]["added"]
        assert result["io_hashes"]["command_sha256"] == hashlib.sha256(
            b"create:print('hi')"
        ).hexdigest()
        assert "pending" not in result
        assert "Agent" not in result["summary"]
        assert "Bash" not in result["summary"]
        assert fake.exec_count == 1
        assert fake.exec_calls[0][0] == scope.workspace_id()

    async def test_draft_files_persist_and_stay_isolated_by_scope(self) -> None:
        service, fake, _ = self.make_service()
        a = SandboxScope(tenant_id="t1", session_id="s1")
        other_session = SandboxScope(tenant_id="t1", session_id="s2")
        other_tenant = SandboxScope(tenant_id="t2", session_id="s1")
        tm1 = SandboxScope(
            tenant_id="t1", session_id="s1", actor_kind="teammate", actor_id="tm1"
        )
        tm2 = SandboxScope(
            tenant_id="t1", session_id="s1", actor_kind="teammate", actor_id="tm2"
        )
        await service.run_command(a, "create:print('draft')")
        again = await service.run_command(a, "read")
        assert again["stdout"] == "print('draft')"
        for isolated in (other_session, other_tenant, tm1, tm2):
            await service.run_command(isolated, "create:print('other')")
            missing_for_a = await service.run_command(isolated, "read")
            assert missing_for_a["stdout"] == "print('other')"
        read_back = await service.run_command(a, "read")
        assert read_back["stdout"] == "print('draft')"
        called_workspaces = {call[0] for call in fake.exec_calls}
        assert len(called_workspaces) == 5

    async def test_foreground_timeout_and_nonzero_exit_inline(self) -> None:
        service, fake, _ = self.make_service()
        scope = SandboxScope(tenant_id="t1", session_id="s1")
        fake.next_result = CommandResult(
            exit_code=None,
            signal=9,
            timed_out=True,
            stdout="partial-output",
            stderr="",
            stdout_sha256=hashlib.sha256(b"partial-output").hexdigest(),
            stderr_sha256=hashlib.sha256(b"").hexdigest(),
            duration_ms=12000,
            image_digest="sha256:img",
            environment_lock_hash="env",
            runtime_version="rt",
        )
        timed = await service.run_command(scope, "sleep 999", timeout=12)
        assert timed["ok"] is True
        assert timed["timed_out"] is True
        assert timed["exit_code"] is None
        assert timed["stdout"] == "partial-output"
        assert timed["exploratory"] is True
        assert timed["kind"] == "draft_smoke"
        assert "pending" not in timed

        fake.next_result = None
        failed = await service.run_command(scope, "fail-now", timeout=10)
        assert failed["ok"] is True
        assert failed["timed_out"] is False
        assert failed["exit_code"] == 3
        assert failed["stdout"] == "partial\n"
        assert failed["stderr"] == "boom\n"
        assert "pending" not in failed

    async def test_background_command_returns_log_path_without_pending(self) -> None:
        service, fake, _ = self.make_service()
        scope = SandboxScope(tenant_id="t1", session_id="s1")
        result = await service.run_command(scope, "sleep 5", run_in_background=True)
        assert result["ok"] is True
        assert result["background"] is True
        assert result["exploratory"] is True
        assert result["kind"] == "draft_smoke"
        assert "pending" not in result
        log_path = result["log_path"]
        assert log_path.endswith(".log")
        assert not log_path.startswith("/")
        limits = fake.exec_calls[-1][2]
        assert limits.run_in_background is True
        assert limits.background_log_path == log_path
        assert limits.background_hard_seconds <= 120
        assert fake.exec_calls[-1][1] == "sleep 5"

    async def test_idle_ttl_reaps_workspace_and_preserves_active_within_ttl(self) -> None:
        config = DraftSandboxConfig(ttl_seconds=3600)
        service, fake, clock = self.make_service(config=config)
        scope = SandboxScope(tenant_id="t1", session_id="s1")
        other = SandboxScope(tenant_id="t1", session_id="s2")
        ws = scope.workspace_id()
        await service.run_command(scope, "create:print(1)")
        clock.advance(3500)
        await service.run_command(scope, "read")
        assert fake.destroy_calls == []
        clock.advance(500)
        await service.run_command(other, "echo hi")
        assert await service.reap_expired() == ()
        assert fake.destroy_calls == []
        clock.advance(3500)
        expired_now = await service.reap_expired()
        assert expired_now == (ws,)
        assert fake.destroy_calls == [ws]
        assert fake.destroy_calls.count(other.workspace_id()) == 0

    async def test_ttl_destroy_wipes_draft_files_for_next_run(self) -> None:
        config = DraftSandboxConfig(ttl_seconds=60)
        service, fake, clock = self.make_service(config=config)
        scope = SandboxScope(tenant_id="t1", session_id="s1")
        await service.run_command(scope, "create:print(7)")
        clock.advance(120)
        await service.reap_expired()
        after = await service.run_command(scope, "read")
        assert after["exit_code"] == 1
        assert "draft.py" not in fake.files.get(scope.workspace_id(), {})

    async def test_max_workspaces_evicts_least_recently_used(self) -> None:
        config = DraftSandboxConfig(max_workspaces=2, ttl_seconds=86400)
        service, fake, clock = self.make_service(config=config)
        s1 = SandboxScope(tenant_id="t1", session_id="s1")
        s2 = SandboxScope(tenant_id="t1", session_id="s2")
        s3 = SandboxScope(tenant_id="t1", session_id="s3")
        await service.run_command(s1, "echo 1")
        clock.advance(10)
        await service.run_command(s2, "echo 2")
        clock.advance(10)
        await service.run_command(s3, "echo 3")
        assert s1.workspace_id() in fake.destroy_calls
        assert s2.workspace_id() not in fake.destroy_calls
        assert s3.workspace_id() not in fake.destroy_calls

    async def test_explicit_destroy_calls_provider(self) -> None:
        service, fake, _ = self.make_service()
        scope = SandboxScope(tenant_id="t1", session_id="s1")
        await service.run_command(scope, "create:print(1)")
        await service.destroy(scope)
        assert fake.destroy_calls == [scope.workspace_id()]

    @pytest.mark.parametrize(
        "command,timeout,bg",
        [
            ("", 60, False),
            ("   \n", 60, False),
            ("x" * 20001, 60, False),
            ("echo ok", 0, False),
            ("echo ok", 121, False),
            ("echo ok", True, False),
            ("echo ok", 60.5, False),
            ("echo ok", 60, "yes"),
        ],
    )
    async def test_invalid_arguments_never_reach_sandbox(
        self, command: Any, timeout: Any, bg: Any
    ) -> None:
        service, fake, _ = self.make_service()
        scope = SandboxScope(tenant_id="t1", session_id="s1")
        with pytest.raises(ValueError):
            await service.run_command(scope, command, timeout=timeout, run_in_background=bg)
        assert fake.exec_count == 0

    async def test_write_and_read_file_use_isolated_workspace_and_safe_paths(self) -> None:
        service, fake, _ = self.make_service()
        scope = SandboxScope(tenant_id="t1", session_id="s1")
        await service.write_file(scope, "sub/draft.py", "print(1)")
        assert fake.write_calls == [(scope.workspace_id(), "sub/draft.py", b"print(1)")]
        read = await service.read_file(scope, "sub/draft.py")
        assert read == b"print(1)"
        with pytest.raises(ValueError):
            await service.read_file(scope, "../other/secret")
        with pytest.raises(ValueError):
            await service.write_file(scope, "/etc/passwd", b"x")
        assert len(fake.write_calls) == 1
