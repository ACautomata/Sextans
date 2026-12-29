from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from microsandbox import (
    ExecEventType,
    FsEntryKind,
    MountKind,
    Network,
    PullPolicy,
    SecurityProfile,
)
from runtime.app.sandbox.gvisor import (
    GvisorCommandBuilder,
    GvisorConfig,
    GvisorSandboxProvider,
    RunscOutcome,
)
from runtime.app.sandbox.microsandbox import (
    MicrosandboxConfig,
    MicrosandboxSandboxProvider,
)
from runtime.app.sandbox.model import (
    CommandLimits,
    SandboxScope,
)
from runtime.app.sandbox.process import SANDBOX_ENV
from runtime.app.sandbox.use_case import DraftSandboxService

ENV_WHITELIST = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "TZ",
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
    }
)


class FakeProcessTree:
    def kill_all(self, root_pid: int) -> None:
        pids = [root_pid]

        def collect(pid: int) -> None:
            out = subprocess.run(
                ["pgrep", "-P", str(pid)],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.split()
            for item in out:
                child = int(item)
                pids.append(child)
                collect(child)

        collect(root_pid)
        for pid in reversed(pids):
            with suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)


class FakeFsEntry:
    def __init__(self, path: str, kind: FsEntryKind, size: int) -> None:
        self.path = path
        self.kind = kind
        self.size = size
        self.mode = 0o644
        self.modified = None


class FakeExecEvent:
    def __init__(
        self, event_type: ExecEventType, data: bytes | None = None, code: int | None = None
    ) -> None:
        self.event_type = event_type
        self.data = data
        self.code = code
        self.pid = None


class FakeExecSink:
    def __init__(self, stream: asyncio.StreamWriter | None) -> None:
        self._stream = stream

    async def write(self, data: bytes) -> None:
        if self._stream is not None:
            self._stream.write(data)
            await self._stream.drain()

    async def close(self) -> None:
        if self._stream is not None:
            self._stream.close()
            with suppress(Exception):
                await self._stream.wait_closed()


class FakeExecHandle:
    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        vm: FakeMicrosandboxVM,
        stdin_bytes: bytes | None,
    ) -> None:
        self.proc = proc
        self.id = f"exec-{uuid4().hex[:8]}"
        self._vm = vm
        self._stdin_bytes = stdin_bytes
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._started = False
        self._exited = False
        self._readers: list[asyncio.Task[None]] = []

    def _ensure_started(self) -> None:
        if self._started:
            return
        self._started = True
        self._readers = [
            asyncio.create_task(self._reader(self.proc.stdout, "stdout")),
            asyncio.create_task(self._reader(self.proc.stderr, "stderr")),
        ]
        asyncio.create_task(self._finish())

    async def _reader(
        self, stream: asyncio.StreamReader | None, tag: str
    ) -> None:
        if stream is not None:
            while True:
                chunk = await stream.read(16384)
                if not chunk:
                    break
                await self._queue.put((tag, chunk))

    async def _finish(self) -> None:
        rc = await self.proc.wait()
        if self._readers:
            await asyncio.gather(*self._readers)
        await self._queue.put(("exit", rc))

    def take_stdin(self) -> FakeExecSink:
        return FakeExecSink(self.proc.stdin)

    async def recv(self) -> FakeExecEvent | None:
        if self._exited:
            return None
        self._ensure_started()
        if self._stdin_bytes is not None and self.proc.stdin is not None:
            data = self._stdin_bytes
            self._stdin_bytes = None

            async def feed() -> None:
                self.proc.stdin.write(data)
                await self.proc.stdin.drain()
                self.proc.stdin.close()

            asyncio.create_task(feed())
        tag, value = await self._queue.get()
        if tag == "stdout":
            return FakeExecEvent(ExecEventType.STDOUT, data=value)
        if tag == "stderr":
            return FakeExecEvent(ExecEventType.STDERR, data=value)
        self._exited = True
        return FakeExecEvent(ExecEventType.EXITED, code=int(value))

    async def wait(self) -> tuple[int, bool]:
        self._ensure_started()
        rc = await self.proc.wait()
        return rc, False

    async def signal(self, sig: int) -> None:
        with suppress(ProcessLookupError):
            os.killpg(self.proc.pid, sig)

    async def kill(self) -> None:
        if self.proc.returncode is None:
            PROCESS_TREE.kill_all(self.proc.pid)


class FakeMicrosandboxFs:
    def __init__(self, vm: FakeMicrosandboxVM) -> None:
        self._vm = vm

    def _resolve(self, path: str) -> Path:
        root = self._vm.root.resolve()
        target = (root / path.lstrip("/")).resolve()
        if not target.is_relative_to(root):
            raise PermissionError("path escapes fake guest root")
        return target

    async def read(self, path: str) -> bytes:
        return await asyncio.to_thread(self._resolve(path).read_bytes)

    async def exists(self, path: str) -> bool:
        return await asyncio.to_thread(self._resolve(path).exists)

    async def write(self, path: str, data: bytes) -> None:
        def write_bytes() -> None:
            target = self._resolve(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

        await asyncio.to_thread(write_bytes)

    async def list(self, path: str) -> list[FakeFsEntry]:
        target = self._resolve(path)

        def entries() -> list[FakeFsEntry]:
            result: list[FakeFsEntry] = []
            if not target.exists():
                return result
            for child in sorted(target.iterdir()):
                guest_path = "/" + str(child.relative_to(self._vm.root))
                if child.is_symlink():
                    kind = FsEntryKind.SYMLINK
                elif child.is_dir():
                    kind = FsEntryKind.DIRECTORY
                else:
                    kind = FsEntryKind.FILE
                size = child.lstat().st_size
                result.append(FakeFsEntry(guest_path, kind, size))
            return result

        return await asyncio.to_thread(entries)


class FakeMicrosandboxVM:
    def __init__(self, name: str, kwargs: dict[str, Any], root: Path) -> None:
        self.name = name
        self.kwargs = kwargs
        self.root = root
        self.fs = FakeMicrosandboxFs(self)
        self.handles: list[FakeExecHandle] = []
        self.exec_calls: list[dict[str, Any]] = []
        self.destroyed = False
        self.pause_calls = 0
        self.root.mkdir(parents=True, exist_ok=True)

    async def pause(self) -> None:
        self.pause_calls += 1
        raise AssertionError("pause must never be called on draft sandboxes")

    def _resolve_cwd(self, guest_cwd: str | None) -> str:
        rel = (guest_cwd or "/tmp").lstrip("/")
        host = self.root / rel
        host.mkdir(parents=True, exist_ok=True)
        return str(host)

    async def exec_stream(
        self,
        cmd: str,
        args: list[str] | None = None,
        **kwargs: Any,
    ) -> FakeExecHandle:
        self.exec_calls.append(
            {"cmd": cmd, "args": list(args or []), "kwargs": dict(kwargs)}
        )
        host_cmd = cmd
        if cmd.endswith("python3") and not os.path.exists(cmd):
            host_cmd = sys.executable
        host_tmp = str(self.root / "tmp") + "/"
        mapped_args = [
            a.replace("/tmp/", host_tmp) if isinstance(a, str) else a
            for a in (args or [])
        ]
        cwd = self._resolve_cwd(kwargs.get("cwd"))
        env = dict(kwargs.get("env") or SANDBOX_ENV)
        stdin_val = kwargs.get("stdin")
        use_pipe = stdin_val is not None
        stdin_arg = (
            asyncio.subprocess.PIPE
            if stdin_val is not None
            else asyncio.subprocess.DEVNULL
        )
        proc = await asyncio.create_subprocess_exec(
            host_cmd,
            *mapped_args,
            cwd=cwd,
            env=env,
            stdin=stdin_arg,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        stdin_bytes = stdin_val if isinstance(stdin_val, bytes) else None
        if use_pipe and stdin_bytes is None:
            handle = FakeExecHandle(proc, self, None)
        else:
            handle = FakeExecHandle(proc, self, stdin_bytes)
        self.handles.append(handle)
        return handle

    async def kill(self, timeout: float | None = None) -> None:
        for handle in self.handles:
            await handle.kill()
        await asyncio.gather(
            *(h.proc.wait() for h in self.handles), return_exceptions=True
        )

    async def destroy(
        self, force: bool = False, timeout: float | None = None
    ) -> None:
        await self.kill()
        self.destroyed = True
        shutil.rmtree(self.root, ignore_errors=True)


class FakeMicrosandboxFactory:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.vms: list[FakeMicrosandboxVM] = []

    async def __call__(self, name: str, **kwargs: Any) -> FakeMicrosandboxVM:
        self.calls.append((name, dict(kwargs)))
        vm = FakeMicrosandboxVM(
            name, dict(kwargs), self.base_dir / f"vm-{len(self.vms)}"
        )
        self.vms.append(vm)
        return vm


@dataclass
class FakeCgroupFaultConfig:
    missing_dir: bool = False
    omitted_files: set[str] = field(default_factory=set)


class FakeRunscRunner:
    """Simulates runsc CLI on local POSIX processes with mount mapping."""

    def __init__(self, cgroup_mount: Path) -> None:
        self.cgroup_mount = cgroup_mount
        self.calls: list[list[str]] = []
        self.configs: dict[str, dict[str, Any]] = {}
        self.bundles: dict[str, str] = {}
        self.procs: dict[str, asyncio.subprocess.Process] = {}
        self.deleted: list[str] = []
        self.cgroup_dirs: dict[str, Path] = {}
        self.cgroup_snapshots: dict[str, dict[str, str]] = {}
        self.scoped_subcommands: list[str] = []
        self.cgroup_faults = FakeCgroupFaultConfig()

    @staticmethod
    def _flag_value(argv: list[str], name: str) -> str | None:
        prefix = f"{name}="
        for index, token in enumerate(argv):
            if token.startswith(prefix):
                return token[len(prefix) :]
            if token == name and index + 1 < len(argv):
                return argv[index + 1]
        return None

    async def run(
        self, argv: list[str], timeout_seconds: float | None = None
    ) -> RunscOutcome:
        self.calls.append(list(argv))
        is_scoped = argv[0] == "systemd-run"
        inner = list(argv)
        if is_scoped:
            assert "--" in argv
            inner = argv[argv.index("--") + 1 :]
            assert inner and inner[0].endswith("runsc")
        sub_index = next(
            i for i, tok in enumerate(inner[1:], start=1) if not tok.startswith("-")
        )
        sub = inner[sub_index]
        rest = inner[sub_index + 1 :]
        if is_scoped:
            self.scoped_subcommands.append(sub)
        assert sub in {"create", "start", "wait", "kill", "delete"}
        if sub == "create":
            return self._create(rest)
        if sub == "start":
            return await self._start(rest)
        if sub == "wait":
            return await self._wait(rest, timeout_seconds)
        if sub == "kill":
            return self._kill(rest)
        return self._delete(rest)

    def _create(self, rest: list[str]) -> RunscOutcome:
        bundle = self._flag_value(rest, "--bundle")
        assert bundle is not None
        cid = rest[-1]
        config = json.loads((Path(bundle) / "config.json").read_text())
        self.configs[cid] = config
        self.bundles[cid] = bundle
        if not self.cgroup_faults.missing_dir:
            cg_rel = str(config["linux"]["cgroupsPath"]).lstrip("/")
            cg_dir = self.cgroup_mount / cg_rel
            cg_dir.mkdir(parents=True, exist_ok=True)
            for name in ("cpu.max", "memory.max", "memory.swap.max", "pids.max"):
                if name not in self.cgroup_faults.omitted_files:
                    (cg_dir / name).touch()
            self.cgroup_dirs[cid] = cg_dir
        return RunscOutcome(returncode=0)

    async def _start(self, rest: list[str]) -> RunscOutcome:
        cid = rest[-1]
        config = self.configs[cid]
        mount_sources: dict[str, str] = {}
        for m in config.get("mounts", []):
            dest = m["destination"]
            if m.get("type") == "tmpfs":
                if dest in ("/workspace", "/tmp"):
                    ws_host = (
                        self.cgroup_mount.parent / "gvisor-tmpfs" / f"{cid}-{dest[1:]}"
                    )
                    ws_host.mkdir(parents=True, exist_ok=True)
                    mount_sources[dest] = str(ws_host)
            elif m.get("type") == "bind" and m.get("source"):
                mount_sources[dest] = m["source"]
        ordered_mounts = sorted(
            mount_sources.items(), key=lambda kv: len(kv[0]), reverse=True
        )
        cg_dir = self.cgroup_dirs.get(cid)
        self.cgroup_snapshots[cid] = (
            {
                name: (cg_dir / name).read_text()
                for name in ("cpu.max", "memory.max", "memory.swap.max", "pids.max")
                if (cg_dir / name).exists()
            }
            if cg_dir is not None
            else {}
        )

        def map_text(text: str) -> str:
            if " " in text or "\n" in text:
                return text.replace(
                    "/io/stdout", mount_sources.get("/io", "/io") + "/stdout"
                ).replace(
                    "/io/stderr", mount_sources.get("/io", "/io") + "/stderr"
                )
            for dest, src in ordered_mounts:
                if text == dest:
                    return src
                if text.startswith(dest + "/"):
                    return src + text[len(dest) :]
            return text

        args = [
            sys.executable
            if a.endswith("python3") and not os.path.exists(a)
            else map_text(a)
            for a in config["process"]["args"]
        ]
        exe = args[0]
        cwd = map_text(config["process"]["cwd"])
        env = dict(item.split("=", 1) for item in config["process"]["env"])
        proc = await asyncio.create_subprocess_exec(
            exe,
            *args[1:],
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        self.procs[cid] = proc
        return RunscOutcome(returncode=0)

    async def _wait(
        self, rest: list[str], timeout_seconds: float | None
    ) -> RunscOutcome:
        cid = rest[-1]
        proc = self.procs[cid]
        coro = proc.wait()
        rc = (
            await asyncio.wait_for(coro, timeout=timeout_seconds)
            if timeout_seconds is not None
            else await coro
        )
        status = 128 - rc if rc < 0 else rc
        return RunscOutcome(
            returncode=0,
            stdout=json.dumps({"id": cid, "exitStatus": status}) + "\n",
        )

    def _kill(self, rest: list[str]) -> RunscOutcome:
        cid = next(token for token in reversed(rest) if not token.isdigit())
        proc = self.procs.get(cid)
        if proc is not None and proc.returncode is None:
            PROCESS_TREE.kill_all(proc.pid)
        return RunscOutcome(returncode=0)

    def _delete(self, rest: list[str]) -> RunscOutcome:
        cid = rest[-1]
        force = "--force" in rest
        proc = self.procs.get(cid)
        if proc is not None and proc.returncode is None and not force:
            return RunscOutcome(returncode=1, stderr="container still running")
        self.deleted.append(cid)
        self.procs.pop(cid, None)
        cg_dir = self.cgroup_dirs.pop(cid, None)
        if cg_dir is not None:
            shutil.rmtree(cg_dir, ignore_errors=True)
        for suffix in ("workspace", "tmp"):
            tmp_ws = self.cgroup_mount.parent / "gvisor-tmpfs" / f"{cid}-{suffix}"
            shutil.rmtree(tmp_ws, ignore_errors=True)
        shutil.rmtree(self.bundles.get(cid, ""), ignore_errors=True)
        return RunscOutcome(returncode=0)


PROCESS_TREE = FakeProcessTree()


class SandboxAdapterFactory:
    """Builds fresh adapter instances around local process-backed doubles."""

    def __init__(self, tmp_root: Path) -> None:
        self.tmp_root = tmp_root
        self.micro_factory = FakeMicrosandboxFactory(tmp_root / "micro")
        self.runsc_bin = self._make_runsc(tmp_root)
        self.cgroup_mount = tmp_root / "cgroup"
        self.cgroup_mount.mkdir(parents=True, exist_ok=True)
        self.rootfs = tmp_root / "rootfs"
        self.rootfs.mkdir(parents=True, exist_ok=True)
        self.gvisor_runner = FakeRunscRunner(self.cgroup_mount)
        self.micro_provider = MicrosandboxSandboxProvider(
            MicrosandboxConfig(
                image="sextans-numerics:test",
                image_digest="sha256:" + "9" * 64,
            ),
            sandbox_factory=self.micro_factory,
        )
        self.gvisor_provider = GvisorSandboxProvider(
            GvisorConfig(
                runsc_path=str(self.runsc_bin),
                runsc_sha256=hashlib.sha256(
                    self.runsc_bin.read_bytes()
                ).hexdigest(),
                template_rootfs=str(self.rootfs),
                bundle_root=str(tmp_root / "gvisor-bundles"),
                cgroup_mount=str(self.cgroup_mount),
                cgroup_parent="sextans-draft",
            ),
            runner=self.gvisor_runner,
        )
        self.kind = "microsandbox"
        self.provider: Any = self.micro_provider

    def select(self, kind: str) -> SandboxAdapterFactory:
        self.kind = kind
        self.provider = self.provider_for(kind)
        return self

    def _make_runsc(self, tmp_root: Path) -> Path:
        binary = tmp_root / "runsc-bin" / "runsc"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(b"pinned-runsc-test-binary")
        binary.chmod(0o755)
        return binary

    def provider_for(self, kind: str) -> Any:
        if kind == "microsandbox":
            return self.micro_provider
        return self.gvisor_provider


class TestSandboxProviderProtocolContract:
    @pytest.fixture(params=["microsandbox", "gvisor"])
    def bundle(
        self, request: pytest.FixtureRequest, tmp_path: Path
    ) -> SandboxAdapterFactory:
        return SandboxAdapterFactory(tmp_path).select(str(request.param))

    def limits(self, **overrides: Any) -> CommandLimits:
        base: dict[str, Any] = {"walltime_seconds": 15, "cpu_seconds": 15}
        base.update(overrides)
        return CommandLimits(**base)

    async def test_cross_command_persistence_and_workspace_isolation(
        self, bundle: SandboxAdapterFactory
    ) -> None:
        provider = bundle.provider
        limits = self.limits()
        await provider.write_file("ws-a", "draft.py", b"VALUE = 42\nprint(VALUE)\n")
        first = await provider.exec("ws-a", "echo 42 > result.txt", limits)
        assert first.exit_code == 0
        second = await provider.exec("ws-a", "cat result.txt", limits)
        assert second.exit_code == 0
        assert second.stdout.strip() == "42"
        py_out = await provider.exec(
            "ws-a", "cat draft.py", limits
        )
        assert "VALUE = 42" in py_out.stdout
        assert await provider.read_file("ws-a", "draft.py") == b"VALUE = 42\nprint(VALUE)\n"
        assert second.file_hashes.get("result.txt") == hashlib.sha256(b"42\n").hexdigest()
        isolated = await provider.exec("ws-b", "cat result.txt", limits)
        assert isolated.exit_code != 0

    async def test_nonzero_exit_reports_real_exit_code(
        self, bundle: SandboxAdapterFactory
    ) -> None:
        provider = bundle.provider
        result = await provider.exec(
            "ws-nz", "printf 'before\\n'; printf 'err-line\\n' >&2; exit 7", self.limits()
        )
        assert result.exit_code == 7
        assert result.timed_out is False
        assert "before" in result.stdout
        assert "err-line" in result.stderr

    async def test_large_streams_truncated_with_full_sha256_and_no_deadlock(
        self, bundle: SandboxAdapterFactory
    ) -> None:
        provider = bundle.provider
        code = "import sys; sys.stdout.write('A'*102400); sys.stderr.write('B'*90000)"
        limits = self.limits(max_stdout_bytes=65536, max_stderr_bytes=32768)
        result = await provider.exec("ws-big", f"python3 -c {json.dumps(code)}", limits)
        expected_out = b"A" * 102400
        expected_err = b"B" * 90000
        assert result.exit_code == 0
        assert result.stdout_truncated is True
        assert result.stderr_truncated is True
        assert len(result.stdout.encode("utf-8")) == 65536
        assert len(result.stderr.encode("utf-8")) == 32768
        assert result.stdout_sha256 == hashlib.sha256(expected_out).hexdigest()
        assert result.stderr_sha256 == hashlib.sha256(expected_err).hexdigest()
        assert result.stdout == ("A" * 65536)

    async def test_timeout_kills_process_group_and_captures_partial_output(
        self, bundle: SandboxAdapterFactory
    ) -> None:
        provider = bundle.provider
        command = "echo child-start; sh -c 'sleep 20' & echo $! > child.pid; sleep 20"
        limits = self.limits(walltime_seconds=1, cpu_seconds=5)
        started = asyncio.get_running_loop().time()
        result = await provider.exec("ws-timeout", command, limits)
        elapsed = asyncio.get_running_loop().time() - started
        assert result.timed_out is True
        assert result.exit_code is None
        assert result.signal == 9
        assert "child-start" in result.stdout
        assert elapsed < 8.0
        pid_text = (await provider.read_file("ws-timeout", "child.pid")).decode().strip()
        child_pid = int(pid_text)

        def alive() -> bool:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                return True
            return True

        for _ in range(25):
            if not alive():
                break
            await asyncio.sleep(0.1)
        assert not alive(), f"child process {child_pid} survived timeout kill"

    async def test_background_logs_continuously_and_enforces_hard_timeout(
        self, bundle: SandboxAdapterFactory
    ) -> None:
        provider = bundle.provider
        limits = self.limits(
            run_in_background=True,
            walltime_seconds=60,
            background_hard_seconds=1,
            background_log_path="logs/background.log",
        )
        command = "echo line-one; sleep 0.4; echo line-two; sleep 20"
        started = asyncio.get_running_loop().time()
        result = await provider.exec("ws-bg", command, limits)
        elapsed = asyncio.get_running_loop().time() - started
        assert elapsed < 2.0, "background exec must return immediately"
        assert result.timed_out is False

        saw_early_line = False
        saw_marker = False
        text = ""
        deadline = asyncio.get_running_loop().time() + 20.0
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.1)
            try:
                raw = await provider.read_file("ws-bg", "logs/background.log")
            except FileNotFoundError:
                continue
            text = raw.decode("utf-8", errors="replace")
            if "line-one" in text and "line-two" in text:
                saw_early_line = True
            if "超时" in text:
                saw_marker = True
                break
        assert saw_early_line or saw_marker
        assert saw_marker, "background timeout marker was never written to log"
        await asyncio.sleep(1.0)
        text = (await provider.read_file("ws-bg", "logs/background.log")).decode(
            "utf-8", errors="replace"
        )
        assert "超时" in text, "background timeout marker was cleared by host sync"
        assert "未唤醒" in text
        await provider.destroy_workspace("ws-bg")
        if bundle.kind == "microsandbox":
            assert all(vm.destroyed for vm in bundle.micro_factory.vms)

    async def test_destroy_workspace_cleans_files_and_processes(
        self, bundle: SandboxAdapterFactory
    ) -> None:
        provider = bundle.provider
        limits = self.limits(
            run_in_background=True,
            background_hard_seconds=30,
            background_log_path="logs/daemon.log",
        )
        await provider.exec("ws-clean", "echo ready; sleep 30", limits)
        await provider.exec("ws-clean", "echo persistent > keep.txt", self.limits())
        await provider.destroy_workspace("ws-clean")
        with pytest.raises(FileNotFoundError):
            await provider.read_file("ws-clean", "keep.txt")
        if bundle.kind == "gvisor":
            assert bundle.gvisor_runner.procs == {}
            assert all(call[0] == "systemd-run" for call in bundle.gvisor_runner.calls)

    async def test_path_traversal_and_symlink_escape_rejected(
        self, bundle: SandboxAdapterFactory
    ) -> None:
        provider = bundle.provider
        for bad in ("../secret", "/etc/passwd", "a/../../b"):
            with pytest.raises(ValueError):
                await provider.write_file("ws-safe", bad, b"bad")
            with pytest.raises(ValueError):
                await provider.read_file("ws-safe", bad)
        if bundle.kind == "gvisor":
            secret = bundle.tmp_root / "outside-secret.txt"
            secret.write_bytes(b"TOP-SECRET")
            ws_dir = Path(bundle.gvisor_provider.workspace_host_dir("ws-safe"))
            ws_dir.mkdir(parents=True, exist_ok=True)
            os.symlink(secret, ws_dir / "link.txt")
            with pytest.raises((ValueError, OSError)):
                await provider.read_file("ws-safe", "link.txt")
            with pytest.raises((ValueError, OSError)):
                await provider.write_file("ws-safe", "link.txt", b"OVERWRITE")
            assert secret.read_bytes() == b"TOP-SECRET"

    async def test_inner_service_end_to_end_over_adapter(
        self, bundle: SandboxAdapterFactory
    ) -> None:
        service = DraftSandboxService(bundle.provider)
        scope = SandboxScope(
            tenant_id="tenant-1", session_id="session-1"
        )
        await service.write_file(scope, "step1.py", b"print('draft-ok')\n")
        run = await service.run_command(scope, "python3 step1.py", timeout=15)
        assert run["ok"] is True
        assert run["kind"] == "draft_smoke"
        assert run["exploratory"] is True
        assert "draft-ok" in str(run["stdout"])
        assert "pending" not in run
        bg = await service.run_command(
            scope, "echo started; sleep 10", timeout=10, run_in_background=True
        )
        assert bg["background"] is True
        assert isinstance(bg["log_path"], str)
        assert "pending" not in bg
        log_content = b""
        for _ in range(40):
            log_content = await service.read_file(scope, str(bg["log_path"]))
            if b"started" in log_content:
                break
            await asyncio.sleep(0.05)
        assert b"started" in log_content
        await service.close()


    async def test_background_receipt_preserves_file_manifest(
        self, bundle: SandboxAdapterFactory
    ) -> None:
        service = DraftSandboxService(bundle.provider)
        scope = SandboxScope(tenant_id="t1", session_id="s1")
        await service.write_file(scope, "base.txt", b"existing")
        fg = await service.run_command(scope, "cat base.txt")
        count_before = int(fg["file_count"])
        bg = await service.run_command(
            scope, "echo ok", run_in_background=True
        )
        assert bg["file_diff"] == {
            "added": [],
            "modified": [],
            "removed": [],
        }
        assert bg["file_count"] == count_before
        await service.close()

    async def test_write_file_respects_file_quota(
        self, bundle: SandboxAdapterFactory
    ) -> None:
        provider = bundle.provider
        oversized = b"x" * (16 * 1024 * 1024 + 1)
        with pytest.raises(ValueError):
            await provider.write_file("ws-quota", "too-big.bin", oversized)
        await provider.destroy_workspace("ws-quota")


    async def test_gvisor_cgroup_v2_limits_written_before_start(
        self, tmp_path: Path
    ) -> None:
        factory = SandboxAdapterFactory(tmp_path)
        limits = CommandLimits(
            run_in_background=True,
            background_hard_seconds=10,
            cpus=2,
            memory_bytes=256 * 1024**2,
            max_processes=32,
        )
        await factory.gvisor_provider.exec("ws-cg", "echo ok", limits)
        assert len(factory.gvisor_runner.cgroup_snapshots) == 1
        snap = next(iter(factory.gvisor_runner.cgroup_snapshots.values()))
        assert snap == {
            "cpu.max": "200000 100000",
            "memory.max": str(256 * 1024**2),
            "memory.swap.max": "0",
            "pids.max": "32",
        }
        await factory.gvisor_provider.destroy_workspace("ws-cg")


class TestMicrosandboxSecurityConstruction:
    async def test_create_and_exec_options_enforce_security_baseline(
        self, tmp_path: Path
    ) -> None:
        factory = FakeMicrosandboxFactory(tmp_path)
        provider = MicrosandboxSandboxProvider(
            MicrosandboxConfig(image="sextans-numerics:0.3.2"),
            sandbox_factory=factory,
        )
        result = await provider.exec("ws-sec", "echo hi", CommandLimits(walltime_seconds=5))
        assert result.exit_code == 0
        assert len(factory.calls) == 1
        kwargs = factory.calls[0][1]
        assert kwargs["user"] == "10001:10001"
        assert kwargs["security"] == SecurityProfile.RESTRICTED
        assert kwargs["pull_policy"] == PullPolicy.NEVER
        assert kwargs["network"] == Network.none()
        assert kwargs["network"].policy.default_egress.value == "deny"
        assert kwargs["network"].policy.default_ingress.value == "deny"
        assert kwargs["cpus"] == 2
        assert kwargs["memory"] > 0
        assert isinstance(kwargs["cmd"], list)
        assert "uvicorn" not in json.dumps(kwargs["cmd"])
        volumes = kwargs.get("volumes") or {}
        for mount in volumes.values():
            assert mount.kind != MountKind.BIND
        exec_calls = [
            call for call in factory.vms[0].exec_calls if call["cmd"] != "/bin/mkdir"
        ]
        assert exec_calls
        call = exec_calls[-1]
        assert call["kwargs"]["user"] == "10001:10001"
        assert set(call["kwargs"]["env"]) == ENV_WHITELIST
        rlimits = call["kwargs"]["rlimits"]
        assert len(rlimits) >= 4
        assert all(vm.pause_calls == 0 for vm in factory.vms)
        await provider.destroy_workspace("ws-sec")
        assert factory.vms[0].destroyed is True
        assert factory.vms[0].pause_calls == 0

    def test_module_ast_forbids_pause_and_optional_import_fallback(self) -> None:
        path = Path("services/agent-runtime/runtime/app/sandbox/microsandbox.py")
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr != "pause"
            assert not isinstance(node, ast.Try) or not any(
                isinstance(item, ast.ImportFrom | ast.Import)
                for stmt in node.body + node.orelse + node.finalbody
                for item in ast.walk(stmt)
            )
        top_imports = [
            node.module
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module
        ]
        assert "microsandbox" in top_imports


class TestGvisorCommandSecurity:
    def make_builder(self, tmp_path: Path) -> GvisorCommandBuilder:
        runsc = tmp_path / "runsc"
        runsc.write_bytes(b"fake-runsc-binary")
        runsc.chmod(0o755)
        rootfs = tmp_path / "rootfs"
        rootfs.mkdir(exist_ok=True)
        return GvisorCommandBuilder(
            GvisorConfig(
                runsc_path=str(runsc),
                runsc_sha256=hashlib.sha256(b"fake-runsc-binary").hexdigest(),
                template_rootfs=str(rootfs),
                bundle_root=str(tmp_path / "bundles"),
                cgroup_mount=str(tmp_path / "cgroup"),
                cgroup_parent="sextans-draft",
            )
        )

    def test_all_runsc_argv_never_uses_do_or_ignore_cgroups(self, tmp_path: Path) -> None:
        builder = self.make_builder(tmp_path)
        cid = "abc123def456"
        vectors = [
            builder.create_argv(cid, str(tmp_path / "bundle")),
            builder.start_argv(cid),
            builder.wait_argv(cid),
            builder.kill_argv(cid, 9),
            builder.delete_argv(cid),
            builder.delete_argv(cid, force=True),
            builder.scope_argv(cid, 120, builder.wait_argv(cid)),
        ]
        for argv in vectors:
            assert "do" not in argv
            assert all("--ignore-cgroups" not in tok for tok in argv)
        scope = vectors[-1]
        assert scope[0] == "systemd-run"
        assert any("Delegate=yes" in token for token in scope)
        for argv in vectors[:-1]:
            assert "--platform=systrap" in argv
            assert "--network=none" in argv
        assert "--platform=systrap" in scope
        assert "--network=none" in scope
        assert "/bin/sleep" not in scope
        create = vectors[0]
        sub_index = next(i for i, tok in enumerate(create) if tok == "create")
        assert "--bundle=" in create[sub_index + 1]
        assert builder.delete_argv(cid, force=True)[-2:] == ["--force", cid] or (
            "--force" in builder.delete_argv(cid, force=True)
        )

    def test_oci_spec_hardening_and_cgroup_limits(self, tmp_path: Path) -> None:
        builder = self.make_builder(tmp_path)
        limits = CommandLimits(
            walltime_seconds=45,
            cpu_seconds=45,
            memory_bytes=512 * 1024**2,
            max_processes=64,
            max_file_bytes=1024**2,
            cpus=2,
        )
        spec = builder.oci_spec(
            cid="cid123",
            workspace_dir=str(tmp_path / "ws"),
            io_dir=str(tmp_path / "io"),
            command="echo ok",
            limits=limits,
            cgroups_path="/sextans-draft/cid123",
        )
        assert spec["root"]["readonly"] is True
        assert spec["process"]["user"]["uid"] == 10001
        assert spec["process"]["user"]["gid"] == 10001
        assert spec["process"]["noNewPrivileges"] is True
        caps = spec["process"]["capabilities"]
        assert all(caps[key] == [] for key in (
            "bounding", "effective", "inheritable", "permitted", "ambient"
        ))
        env = dict(item.split("=", 1) for item in spec["process"]["env"])
        assert set(env) == ENV_WHITELIST
        assert spec["process"]["rlimits"]
        namespaces = {n["type"] for n in spec["linux"]["namespaces"]}
        assert {"pid", "mount", "network", "ipc", "uts"} <= namespaces
        mounts_text = json.dumps(spec["mounts"])
        assert "docker.sock" not in mounts_text
        sources = [m["source"] for m in spec["mounts"] if m.get("source")]
        assert all(src not in ("/", "/var/run", "/run") for src in sources)
        cg_files = builder.cgroup_v2_files(limits)
        assert cg_files["memory.max"] == str(limits.memory_bytes)
        assert cg_files["memory.swap.max"] == "0"
        assert cg_files["pids.max"] == str(limits.max_processes)
        assert "100000" in cg_files["cpu.max"]

    def test_init_fails_explicitly_on_hash_mismatch_without_fallback(
        self, tmp_path: Path
    ) -> None:
        runsc = tmp_path / "runsc"
        runsc.write_bytes(b"tampered-binary")
        runsc.chmod(0o755)
        rootfs = tmp_path / "rootfs"
        rootfs.mkdir()
        config = GvisorConfig(
            runsc_path=str(runsc),
            runsc_sha256=hashlib.sha256(b"expected-binary").hexdigest(),
            template_rootfs=str(rootfs),
            bundle_root=str(tmp_path / "bundles"),
        )
        with pytest.raises(ValueError, match="runsc"):
            GvisorSandboxProvider(config)

    def test_module_ast_never_builds_do_or_ignore_cgroups(self) -> None:
        path = Path("services/agent-runtime/runtime/app/sandbox/gvisor.py")
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        assert "--ignore-cgroups" not in source
        constants = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]
        assert "do" not in constants
