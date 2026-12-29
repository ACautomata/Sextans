from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
from microsandbox import ExecEventType, FsEntryKind
from runtime.app.sandbox.microsandbox import (
    MicrosandboxConfig,
    MicrosandboxSandboxProvider,
)
from runtime.app.sandbox.model import CommandLimits
from runtime.app.sandbox.process import (
    BACKGROUND_SUPERVISOR_SCRIPT,
    FOREGROUND_SUPERVISOR_SCRIPT,
)
from test_sandbox_adapters_contract import FakeMicrosandboxFactory


class Probe:
    def alive(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True


class EntryRecord:
    def __init__(self, path: str, size: int) -> None:
        self.path = path
        self.kind = FsEntryKind.FILE
        self.size = size


class ScriptedEvent:
    def __init__(self, event_type: ExecEventType, data: bytes = b"", code: int | None = None):
        self.event_type = event_type
        self.data = data
        self.code = code


class NullSink:
    async def write(self, data: bytes) -> None:
        return None

    async def close(self) -> None:
        return None


class ExitHandle:
    def take_stdin(self) -> NullSink:
        return NullSink()

    def __init__(self, code: int = 0) -> None:
        self._code = code
        self._sent = False

    async def recv(self) -> ScriptedEvent | None:
        if self._sent:
            return None
        self._sent = True
        return ScriptedEvent(ExecEventType.EXITED, code=self._code)

    async def signal(self, sig: int) -> None:
        return None

    async def kill(self) -> None:
        return None


class HangingHandle:
    """Emits partial stdout then never exits; signal/kill cannot reap it."""

    def __init__(
        self,
        *,
        raise_on_signal: bool = False,
        raise_on_kill: bool = False,
    ) -> None:
        self.raise_on_signal = raise_on_signal
        self.raise_on_kill = raise_on_kill
        self.signals: list[int] = []
        self.kill_calls = 0
        self._emitted = False

    async def recv(self) -> ScriptedEvent | None:
        if not self._emitted:
            self._emitted = True
            return ScriptedEvent(ExecEventType.STDOUT, data=b"partial-before-hang\n")
        await asyncio.sleep(3600)
        return None

    async def signal(self, sig: int) -> None:
        self.signals.append(sig)
        if self.raise_on_signal:
            raise RuntimeError("guest signal failed")

    async def kill(self) -> None:
        self.kill_calls += 1
        if self.raise_on_kill:
            raise RuntimeError("guest kill failed")


class ScriptedFs:
    def __init__(self, data: bytes = b"", hang: bool = False) -> None:
        self.data = data
        self.hang = hang

    async def list(self, path: str) -> list[EntryRecord]:
        if self.hang:
            await asyncio.sleep(3600)
        if not self.data:
            return []
        return [EntryRecord(path.rstrip("/") + "/out.txt", len(self.data))]

    async def read(self, path: str) -> bytes:
        if self.hang:
            await asyncio.sleep(3600)
        return self.data

    async def exists(self, path: str) -> bool:
        return False


class ScriptedVM:
    def __init__(
        self,
        *,
        handle: Any = None,
        stdout: bytes = b"",
        fs_hang: bool = False,
        kill_raises: bool = False,
        destroy_raises: bool = False,
    ) -> None:
        self.handle = handle
        self.fs = ScriptedFs(data=stdout, hang=fs_hang)
        self.kill_raises = kill_raises
        self.destroy_raises = destroy_raises
        self.kills: list[Any] = []
        self.destroys: list[dict[str, Any]] = []
        self.exec_calls: list[dict[str, Any]] = []

    async def exec_stream(
        self, cmd: str, args: list[str] | None = None, **kwargs: Any
    ) -> Any:
        self.exec_calls.append({"cmd": cmd, "args": list(args or []), "kwargs": kwargs})
        if cmd == "/bin/mkdir" or cmd == "/usr/bin/touch":
            return ExitHandle(0)
        if self.handle is not None:
            return self.handle
        return StaticOutputHandle(self.fs.data)

    async def kill(self, timeout: float | None = None) -> None:
        self.kills.append(timeout)
        if self.kill_raises:
            raise RuntimeError("vm kill failed")

    async def destroy(self, force: bool = False, timeout: float | None = None) -> None:
        self.destroys.append({"force": force, "timeout": timeout})
        if self.destroy_raises:
            raise RuntimeError("vm destroy failed")


class ScriptedFactory:
    def __init__(self, vms: list[ScriptedVM]) -> None:
        self._vms = list(vms)
        self.created: list[ScriptedVM] = []
        self._last_kwargs: dict[str, Any] = {}

    async def __call__(self, name: str, **kwargs: Any) -> ScriptedVM:
        self._last_kwargs = dict(kwargs)
        vm = self._vms.pop(0) if self._vms else None
        if vm is None:
            vm = ScriptedVM(stdout=b"clean\n")
        self.created.append(vm)
        return vm


class StaticOutputHandle:
    def take_stdin(self) -> NullSink:
        return NullSink()

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._step = 0

    async def recv(self) -> ScriptedEvent | None:
        self._step += 1
        if self._step == 1 and self._data:
            return ScriptedEvent(ExecEventType.STDOUT, data=self._data)
        if self._step <= 2:
            return ScriptedEvent(ExecEventType.EXITED, code=0)
        return None

    async def signal(self, sig: int) -> None:
        return None

    async def kill(self) -> None:
        return None


class TestMicrosandboxTimeoutAndCleanup192:
    def make_provider(self, factory: ScriptedFactory) -> MicrosandboxSandboxProvider:
        return MicrosandboxSandboxProvider(
            MicrosandboxConfig(image="sextans-numerics:test"),
            sandbox_factory=factory,
        )

    async def test_unresponsive_handle_timeout_tears_down_vm_and_recovers(self) -> None:
        bad_vm = ScriptedVM(
            handle=HangingHandle(raise_on_signal=True, raise_on_kill=True),
            kill_raises=True,
            destroy_raises=False,
        )
        factory = ScriptedFactory([bad_vm])
        provider = self.make_provider(factory)
        limits = CommandLimits(walltime_seconds=1, cpu_seconds=2)
        started = asyncio.get_running_loop().time()
        result = await provider.exec("ws-unresponsive", "sleep 30", limits)
        elapsed = asyncio.get_running_loop().time() - started

        assert result.timed_out is True
        assert result.exit_code is None
        assert result.signal == 9
        assert "partial-before-hang" in result.stdout
        assert elapsed < limits.walltime_seconds + 5.8, elapsed
        assert bad_vm.kills, "expected VM kill escalation when handle.kill is insufficient"
        assert bad_vm.destroys and bad_vm.destroys[-1]["force"] is True

        # Subsequent command must create a fresh VM rather than reusing broken one.
        factory2 = ScriptedFactory([bad_vm])
        provider2 = self.make_provider(factory2)
        await provider2.exec("ws-unresponsive", "sleep 30", limits)
        recovered = await provider2.exec("ws-unresponsive", "echo clean", limits)
        assert recovered.exit_code == 0
        assert recovered.stdout.strip() == "clean"
        assert len(factory2.created) == 2

    async def test_timeout_escalates_vm_when_handle_kill_is_noop(self) -> None:
        handle = HangingHandle(raise_on_signal=False, raise_on_kill=False)
        vm = ScriptedVM(handle=handle)
        factory = ScriptedFactory([vm])
        provider = self.make_provider(factory)
        result = await provider.exec(
            "ws-noop-kill", "sleep 30", CommandLimits(walltime_seconds=1, cpu_seconds=2)
        )
        assert result.timed_out is True
        assert handle.kill_calls >= 1 or handle.signals
        assert vm.kills, "no-op handle.kill left VM running with orphan processes"
        assert vm.destroys

    async def test_hash_deadline_keeps_command_result_when_guest_fs_hangs(self) -> None:
        vm = ScriptedVM(stdout=b"hash-hang-ok\n", fs_hang=True)
        factory = ScriptedFactory([vm])
        provider = self.make_provider(factory)
        limits = CommandLimits(walltime_seconds=1, cpu_seconds=2)
        started = asyncio.get_running_loop().time()
        result = await provider.exec("ws-hash-hang", "echo ok", limits)
        elapsed = asyncio.get_running_loop().time() - started

        assert result.exit_code == 0
        assert result.timed_out is False
        assert result.stdout == "hash-hang-ok\n"
        assert elapsed < limits.walltime_seconds + 5.8, elapsed
        assert not vm.destroys, "hash timeout alone must not destroy healthy workspace VM"

    async def test_cleanup_exceptions_never_mask_result_or_skip_destroy(self) -> None:
        vm = ScriptedVM(
            handle=HangingHandle(raise_on_signal=True, raise_on_kill=True),
            fs_hang=True,
            kill_raises=True,
            destroy_raises=True,
        )
        provider = self.make_provider(ScriptedFactory([vm]))
        result = await provider.exec(
            "ws-cleanup-err", "sleep 30", CommandLimits(walltime_seconds=1, cpu_seconds=2)
        )
        assert result.timed_out is True
        await provider.destroy_workspace("ws-cleanup-err")
        assert vm.kills and vm.destroys

    async def test_destroy_workspace_attempts_kill_and_destroy_despite_errors(self) -> None:
        vm = ScriptedVM(kill_raises=True, destroy_raises=True)
        provider = self.make_provider(ScriptedFactory([vm]))
        await provider.write_file("ws-destroy", "a.txt", b"hello")
        await provider.destroy_workspace("ws-destroy")
        assert len(vm.kills) == 1
        assert len(vm.destroys) == 1
        await provider.close()


class TestSupervisorProcessTree192:
    async def test_foreground_timeout_kills_setsid_escapee_on_linux_guest(
        self, tmp_path: Path
    ) -> None:
        if not sys.platform.startswith("linux") or not os.path.isdir("/proc"):
            pytest.skip("监督器子进程收养与 /proc 进程树清理需 Linux 客户机内核")
        command = (
            "python3 -c 'import os,time; os.setsid(); "
            "open(\"escape.pid\",\"w\").write(str(os.getpid())); "
            "time.sleep(30)' & "
            "sleep 0.3; echo started; sleep 30"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", FOREGROUND_SUPERVISOR_SCRIPT, "1.5", command],
            cwd=str(tmp_path),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            out, _err = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        assert b"started" in out
        escape_pid = int((tmp_path / "escape.pid").read_text().strip())
        probe = Probe()
        for _ in range(20):
            if not probe.alive(escape_pid):
                break
            await asyncio.sleep(0.1)
        assert not probe.alive(escape_pid), "setsid escapee survived supervisor timeout"

    async def test_foreground_supervisor_reaps_leftover_background_children(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            factory = FakeMicrosandboxFactory(Path(tmp_dir))
            provider = MicrosandboxSandboxProvider(
                MicrosandboxConfig(image="sextans-numerics:test"),
                sandbox_factory=factory,
            )
            ws = "ws-leftover"
            command = (
                'python3 -c "import time; time.sleep(30)" & '
                "echo $! > bg_child.pid; echo done; exit 7"
            )
            try:
                started = asyncio.get_running_loop().time()
                result = await provider.exec(
                    ws, command, CommandLimits(walltime_seconds=10, cpu_seconds=10)
                )
                elapsed = asyncio.get_running_loop().time() - started
                assert result.exit_code == 7
                assert result.timed_out is False
                assert "done" in result.stdout
                assert elapsed < 6.0, "supervisor left lingering child holding stream open"
                pid_text = (await provider.read_file(ws, "bg_child.pid")).decode().strip()
                bg_pid = int(pid_text)
                probe = Probe()
                for _ in range(20):
                    if not probe.alive(bg_pid):
                        break
                    await asyncio.sleep(0.05)
                assert not probe.alive(bg_pid), "foreground command's leftover child survived"
            finally:
                await provider.destroy_workspace(ws)

    async def test_supervised_foreground_exec_uses_tree_supervisor_argv(
        self, tmp_path: Path
    ) -> None:
        factory = FakeMicrosandboxFactory(tmp_path)
        provider = MicrosandboxSandboxProvider(
            MicrosandboxConfig(image="sextans-numerics:test"),
            sandbox_factory=factory,
        )
        result = await provider.exec("ws-argv", "echo hi", CommandLimits(walltime_seconds=5))
        assert result.exit_code == 0
        command_calls = [
            c for c in factory.vms[0].exec_calls if c["args"] and c["args"][0] == "-c"
        ]
        assert command_calls, "expected python tree supervisor for foreground command"
        assert command_calls[-1]["args"][1] == FOREGROUND_SUPERVISOR_SCRIPT
        assert "start_new_session=True" in FOREGROUND_SUPERVISOR_SCRIPT
        assert "prctl(36" in FOREGROUND_SUPERVISOR_SCRIPT
        await provider.destroy_workspace("ws-argv")

    async def test_background_supervisor_timeout_reaps_setsid_on_linux(
        self, tmp_path: Path
    ) -> None:
        if not sys.platform.startswith("linux") or not os.path.isdir("/proc"):
            pytest.skip("后台监督器 /proc 全树清理需 Linux 客户机内核")
        cmd = (
            "python3 -c 'import os,time; os.setsid(); "
            "open(\"bg_escape.pid\",\"w\").write(str(os.getpid())); "
            "time.sleep(30)' & sleep 30"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", BACKGROUND_SUPERVISOR_SCRIPT, "bg.log", "1", cmd],
            cwd=str(tmp_path),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        log_text = (tmp_path / "bg.log").read_text(encoding="utf-8")
        assert "超时" in log_text
        escape_pid = int((tmp_path / "bg_escape.pid").read_text().strip())
        probe = Probe()
        for _ in range(20):
            if not probe.alive(escape_pid):
                break
            await asyncio.sleep(0.1)
        assert not probe.alive(escape_pid)
