from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import posixpath
import shutil
import signal
import stat
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from runtime.app.sandbox.model import CommandLimits, CommandResult, WorkspacePath
from runtime.app.sandbox.process import (
    BACKGROUND_SUPERVISOR_SCRIPT,
    SANDBOX_ENV,
    StreamAccumulator,
)

MIB = 1024 * 1024
MAX_HASHED_FILES = 10_000
CAPABILITY_KEYS = ("bounding", "effective", "inheritable", "permitted", "ambient")
PRIVATE_NAMESPACES = ("pid", "mount", "network", "ipc", "uts")


@dataclass(frozen=True, slots=True)
class GvisorConfig:
    """Pinned runsc binary and fixed OCI template settings for gVisor sandbox."""

    runsc_path: str
    runsc_sha256: str
    template_rootfs: str
    bundle_root: str
    cgroup_mount: str = "/sys/fs/cgroup"
    cgroup_parent: str = "sextans-draft"
    state_root: str | None = None
    runsc_version: str = ""
    image_digest: str = ""
    environment_lock_hash: str = ""

    def __post_init__(self) -> None:
        if not self.runsc_path or not self.template_rootfs or not self.bundle_root:
            raise ValueError("gVisor runsc_path, template_rootfs and bundle_root are required")
        digest = self.runsc_sha256.lower()
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("runsc_sha256 must be a 64-character hex SHA-256 digest")


@dataclass(frozen=True, slots=True)
class RunscOutcome:
    """Exit result of one runsc CLI invocation."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


class BackgroundProcess(Protocol):
    async def stop(self) -> None: ...

    async def wait(self) -> int: ...


class RunscRunner(Protocol):
    """Port for executing runsc/systemd CLI vectors without shell string evaluation."""

    async def run(
        self, argv: Sequence[str], timeout_seconds: float | None = None
    ) -> RunscOutcome: ...

    async def spawn(self, argv: Sequence[str]) -> BackgroundProcess: ...


class SubprocessBackgroundProcess:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc

    async def stop(self) -> None:
        if self._proc.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(self._proc.pid, signal.SIGKILL)
        await self._proc.wait()

    async def wait(self) -> int:
        return await self._proc.wait()


class SubprocessRunscRunner:
    """Async runsc CLI runner using argv vectors (never shell=True, never pipes)."""

    async def run(
        self, argv: Sequence[str], timeout_seconds: float | None = None
    ) -> RunscOutcome:
        proc = await asyncio.create_subprocess_exec(
            *(str(token) for token in argv),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_seconds
            )
        except TimeoutError:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
            raise
        return RunscOutcome(
            returncode=proc.returncode or 0,
            stdout=out.decode("utf-8", errors="replace"),
            stderr=err.decode("utf-8", errors="replace"),
        )

    async def spawn(self, argv: Sequence[str]) -> BackgroundProcess:
        proc = await asyncio.create_subprocess_exec(
            *(str(token) for token in argv),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        return SubprocessBackgroundProcess(proc)


class GvisorCommandBuilder:
    """Pure runsc argv and fixed OCI bundle spec construction (no model-supplied OCI)."""

    def __init__(self, config: GvisorConfig) -> None:
        self._config = config

    def state_root(self) -> str:
        return self._config.state_root or os.path.join(
            os.path.abspath(self._config.bundle_root), "state"
        )

    def base_argv(self) -> list[str]:
        return [
            self._config.runsc_path,
            f"--root={self.state_root()}",
            "--platform=systrap",
            "--network=none",
        ]

    def scope_argv(self, cid: str, wall_seconds: int) -> list[str]:
        return [
            "systemd-run",
            "--scope",
            f"--unit=sextans-draft-{cid}",
            "--property=Delegate=yes",
            "--property=KillMode=control-group",
            f"--property=RuntimeMaxSec={int(wall_seconds) + 30}",
            "--quiet",
            "--collect",
            "/bin/sleep",
            str(int(wall_seconds) + 60),
        ]

    def create_argv(self, cid: str, bundle_dir: str) -> list[str]:
        return [*self.base_argv(), "create", f"--bundle={bundle_dir}", cid]

    def start_argv(self, cid: str) -> list[str]:
        return [*self.base_argv(), "start", cid]

    def wait_argv(self, cid: str) -> list[str]:
        return [*self.base_argv(), "wait", cid]

    def kill_argv(self, cid: str, signal_number: int = 9) -> list[str]:
        return [*self.base_argv(), "kill", "--all", cid, str(int(signal_number))]

    def delete_argv(self, cid: str, force: bool = False) -> list[str]:
        flags = ["--force"] if force else []
        return [*self.base_argv(), "delete", *flags, cid]

    def cgroups_path(self, cid: str) -> str:
        return posixpath.join("/", self._config.cgroup_parent, cid)

    def cgroup_v2_files(self, limits: CommandLimits) -> dict[str, str]:
        return {
            "cpu.max": f"{limits.cpus * 100000} 100000",
            "memory.max": str(limits.memory_bytes),
            "memory.swap.max": "0",
            "pids.max": str(limits.max_processes),
        }

    def oci_spec(
        self,
        cid: str,
        workspace_dir: str,
        io_dir: str,
        command: str,
        limits: CommandLimits,
        cgroups_path: str,
    ) -> dict[str, object]:
        inner_args: list[str]
        if limits.run_in_background:
            inner_args = [
                "/usr/local/bin/python3",
                "-c",
                BACKGROUND_SUPERVISOR_SCRIPT,
                limits.background_log_path,
                str(limits.background_hard_seconds),
                command,
            ]
        else:
            inner_args = ["/bin/sh", "-c", command]
        process_args = [
            "/bin/sh",
            "-c",
            'exec "$@" </dev/null >/io/stdout 2>/io/stderr',
            "_",
            *inner_args,
        ]
        cwd = (
            "/workspace"
            if limits.workdir == "."
            else posixpath.join("/workspace", limits.workdir)
        )
        return {
            "ociVersion": "1.0.2",
            "root": {
                "path": os.path.abspath(self._config.template_rootfs),
                "readonly": True,
            },
            "process": {
                "args": process_args,
                "cwd": cwd,
                "env": [f"{key}={value}" for key, value in SANDBOX_ENV.items()],
                "user": {
                    "uid": 10001,
                    "gid": 10001,
                    "additionalGids": [10001],
                },
                "noNewPrivileges": True,
                "terminal": False,
                "capabilities": {key: [] for key in CAPABILITY_KEYS},
                "rlimits": [
                    {
                        "type": "RLIMIT_CPU",
                        "soft": limits.cpu_seconds,
                        "hard": limits.cpu_seconds,
                    },
                    {
                        "type": "RLIMIT_AS",
                        "soft": limits.memory_bytes,
                        "hard": limits.memory_bytes,
                    },
                    {
                        "type": "RLIMIT_NPROC",
                        "soft": limits.max_processes,
                        "hard": limits.max_processes,
                    },
                    {
                        "type": "RLIMIT_FSIZE",
                        "soft": limits.max_file_bytes,
                        "hard": limits.max_file_bytes,
                    },
                ],
            },
            "mounts": [
                {
                    "destination": "/workspace",
                    "type": "bind",
                    "source": workspace_dir,
                    "options": ["rbind", "rw", "nosuid", "nodev"],
                },
                {
                    "destination": "/io",
                    "type": "bind",
                    "source": io_dir,
                    "options": ["rbind", "rw", "nosuid", "nodev", "noexec"],
                },
                {
                    "destination": "/tmp",
                    "type": "tmpfs",
                    "source": "tmpfs",
                    "options": [
                        "rw",
                        "nosuid",
                        "nodev",
                        f"size={limits.disk_quota_bytes}",
                    ],
                },
                {
                    "destination": "/dev",
                    "type": "tmpfs",
                    "source": "tmpfs",
                    "options": ["rw", "nosuid", "mode=755", "size=65536"],
                },
                {
                    "destination": "/proc",
                    "type": "proc",
                    "source": "proc",
                    "options": [],
                },
            ],
            "linux": {
                "namespaces": [{"type": ns} for ns in PRIVATE_NAMESPACES],
                "cgroupsPath": cgroups_path,
                "resources": {
                    "cpu": {
                        "quota": limits.cpus * 100000,
                        "period": 100000,
                    },
                    "memory": {
                        "limit": limits.memory_bytes,
                        "swap": limits.memory_bytes,
                    },
                    "pids": {"limit": limits.max_processes},
                },
            },
        }


class WorkspaceFileStore:
    """Symlink-safe host workspace file IO via openat dir_fd and O_NOFOLLOW."""

    def __init__(self, max_file_bytes: int) -> None:
        self._max_file_bytes = max_file_bytes

    def _open_parents(
        self, root_dir: str, parts: list[str], create: bool
    ) -> list[int]:
        fds: list[int] = []
        try:
            root_fd = os.open(
                root_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            )
            fds.append(root_fd)
            for segment in parts[:-1]:
                current = fds[-1]
                try:
                    child_fd = os.open(
                        segment,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=current,
                    )
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(segment, 0o777, dir_fd=current)
                    child_fd = os.open(
                        segment,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=current,
                    )
                with suppress(OSError):
                    os.fchmod(child_fd, 0o777)
                fds.append(child_fd)
        except OSError as exc:
            for fd in reversed(fds):
                with suppress(OSError):
                    os.close(fd)
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ValueError("路径包含符号链接或不可安全访问的组件") from exc
            raise
        return fds

    @staticmethod
    def _close_fds(fds: list[int]) -> None:
        for fd in reversed(fds):
            with suppress(OSError):
                os.close(fd)

    def write(self, root_dir: str, path: str, content: bytes) -> None:
        relative = WorkspacePath(path).value
        if len(content) > self._max_file_bytes:
            raise ValueError("草稿文件超过单文件大小配额")
        os.makedirs(root_dir, mode=0o777, exist_ok=True)
        os.chmod(root_dir, 0o777)
        parts = relative.split("/")
        fds = self._open_parents(root_dir, parts, create=True)
        leaf_fd: int | None = None
        try:
            try:
                leaf_fd = os.open(
                    parts[-1],
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                    0o666,
                    dir_fd=fds[-1],
                )
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("目标文件是符号链接，拒绝写入") from exc
                raise
            os.fchmod(leaf_fd, 0o666)
            view = memoryview(content)
            offset = 0
            while offset < len(view):
                offset += os.write(leaf_fd, view[offset:])
        finally:
            if leaf_fd is not None:
                with suppress(OSError):
                    os.close(leaf_fd)
            self._close_fds(fds)

    def read(self, root_dir: str, path: str) -> bytes:
        relative = WorkspacePath(path).value
        if not os.path.isdir(root_dir):
            raise FileNotFoundError(path)
        parts = relative.split("/")
        fds = self._open_parents(root_dir, parts, create=False)
        leaf_fd: int | None = None
        try:
            try:
                leaf_fd = os.open(
                    parts[-1],
                    os.O_RDONLY | os.O_NOFOLLOW,
                    dir_fd=fds[-1],
                )
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("目标文件是符号链接，拒绝读取") from exc
                raise
            st = os.fstat(leaf_fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("只允许读取常规文件")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(leaf_fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            if leaf_fd is not None:
                with suppress(OSError):
                    os.close(leaf_fd)
            self._close_fds(fds)

    def hash_files(self, root_dir: str, limits: CommandLimits) -> dict[str, str]:
        hashes: dict[str, str] = {}
        if not os.path.isdir(root_dir):
            return hashes
        max_files = min(limits.inode_quota, MAX_HASHED_FILES)
        byte_budget = limits.disk_quota_bytes
        for dirpath, dirnames, filenames in os.walk(
            root_dir, topdown=True, followlinks=False
        ):
            dirnames[:] = sorted(
                name
                for name in dirnames
                if not os.path.islink(os.path.join(dirpath, name))
            )
            for name in sorted(filenames):
                if len(hashes) >= max_files:
                    return hashes
                full = os.path.join(dirpath, name)
                st = os.lstat(full)
                if not stat.S_ISREG(st.st_mode) or st.st_size > byte_budget:
                    continue
                fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    hasher = hashlib.sha256()
                    while True:
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                        hasher.update(chunk)
                finally:
                    os.close(fd)
                byte_budget -= st.st_size
                hashes[os.path.relpath(full, root_dir).replace(os.sep, "/")] = (
                    hasher.hexdigest()
                )
        return hashes


class GvisorSandboxProvider:
    """gVisor runsc adapter enforcing fixed OCI bundles and strict lifecycle.

    Lifecycle: systemd-run scope (Delegate=yes) -> runsc create -> cgroup v2
    cpu.max/memory.max/memory.swap.max=0/pids.max -> runsc start -> monotonic
    runsc wait with timeout kill via `runsc kill` SIGKILL -> bounded wait ->
    delete with delete --force fallback. Never runs ad-hoc commands via the
    forbidden runsc subcommand and never skips host cgroup setup, AppArmor,
    SELinux, sysctl or global cgroup settings.
    """

    def __init__(
        self, config: GvisorConfig, runner: RunscRunner | None = None
    ) -> None:
        self._config = config
        self._verify_binary(config)
        if not os.path.isdir(config.template_rootfs):
            raise FileNotFoundError(
                f"gVisor fixed template rootfs is missing: {config.template_rootfs}"
            )
        os.makedirs(config.bundle_root, exist_ok=True)
        self._builder = GvisorCommandBuilder(config)
        os.makedirs(self._builder.state_root(), exist_ok=True)
        self._runner: RunscRunner = runner or SubprocessRunscRunner()
        self._store = WorkspaceFileStore(CommandLimits().max_file_bytes)
        self._containers: dict[str, set[str]] = {}
        self._background: dict[str, set[asyncio.Task[None]]] = {}
        self._scopes: dict[str, BackgroundProcess] = {}

    @staticmethod
    def _verify_binary(config: GvisorConfig) -> None:
        if not os.path.isfile(config.runsc_path):
            raise FileNotFoundError(f"runsc binary is missing: {config.runsc_path}")
        hasher = hashlib.sha256()
        with open(config.runsc_path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
        if hasher.hexdigest() != config.runsc_sha256.lower():
            raise ValueError(f"runsc 二进制 SHA-256 校验失败: {config.runsc_path}")

    def workspace_host_dir(self, workspace_id: str) -> str:
        if (
            not workspace_id
            or workspace_id in (".", "..")
            or any(ch in workspace_id for ch in ("/", "\\", "\x00"))
        ):
            raise ValueError("invalid workspace identifier")
        return os.path.join(
            os.path.abspath(self._config.bundle_root),
            "workspaces",
            workspace_id,
            "workdir",
        )

    def _prepare_workspace(self, workspace_id: str, relative_workdir: str) -> str:
        ws_dir = self.workspace_host_dir(workspace_id)
        os.makedirs(ws_dir, mode=0o777, exist_ok=True)
        os.chmod(ws_dir, 0o777)
        if relative_workdir != ".":
            sub = os.path.realpath(os.path.join(ws_dir, relative_workdir))
            if not sub.startswith(os.path.realpath(ws_dir) + os.sep):
                raise ValueError("workspace cwd escapes workspace root")
            os.makedirs(sub, mode=0o777, exist_ok=True)
            os.chmod(sub, 0o777)
        return ws_dir

    def _image_digest(self) -> str:
        return self._config.image_digest or hashlib.sha256(
            os.path.abspath(self._config.template_rootfs).encode("utf-8")
        ).hexdigest()

    def _env_lock_hash(self) -> str:
        return self._config.environment_lock_hash or hashlib.sha256(
            self._config.runsc_sha256.encode("ascii")
        ).hexdigest()

    def _runtime_version(self) -> str:
        return (
            f"gvisor/{self._config.runsc_version}"
            if self._config.runsc_version
            else "gvisor/runsc"
        )

    async def exec(
        self, workspace_id: str, command: str, limits: CommandLimits
    ) -> CommandResult:
        started = asyncio.get_running_loop().time()
        ws_dir = self._prepare_workspace(workspace_id, limits.workdir)
        if limits.run_in_background:
            self._precreate_log(ws_dir, limits.background_log_path)
        cid = f"draft{uuid4().hex}"
        self._containers.setdefault(workspace_id, set()).add(cid)
        run_root = os.path.join(self._config.bundle_root, "runs", cid)
        io_dir = os.path.join(run_root, "io")
        bundle_dir = os.path.join(self._config.bundle_root, "bundles", cid)
        os.makedirs(io_dir, mode=0o777, exist_ok=True)
        os.chmod(run_root, 0o777)
        os.chmod(io_dir, 0o777)
        os.makedirs(bundle_dir, exist_ok=True)

        cgroups_path = self._builder.cgroups_path(cid)
        spec = self._builder.oci_spec(
            cid=cid,
            workspace_dir=ws_dir,
            io_dir=io_dir,
            command=command,
            limits=limits,
            cgroups_path=cgroups_path,
        )
        Path(bundle_dir, "config.json").write_text(
            json.dumps(spec, indent=2), encoding="utf-8"
        )
        wall_budget = (
            limits.background_hard_seconds
            if limits.run_in_background
            else limits.walltime_seconds
        )
        scope = await self._runner.spawn(
            self._builder.scope_argv(cid, wall_budget)
        )
        self._scopes[cid] = scope

        handed_off_to_background = False
        try:
            await self._create_and_start(cid, bundle_dir, cgroups_path, limits)
            if limits.run_in_background:
                task = asyncio.create_task(
                    self._supervise_background(workspace_id, cid, limits)
                )
                tasks = self._background.setdefault(workspace_id, set())
                tasks.add(task)
                task.add_done_callback(tasks.discard)
                handed_off_to_background = True
                return CommandResult(
                    exit_code=None,
                    stdout="",
                    stderr="",
                    stdout_sha256=hashlib.sha256(b"").hexdigest(),
                    stderr_sha256=hashlib.sha256(b"").hexdigest(),
                    duration_ms=int(
                        (asyncio.get_running_loop().time() - started) * 1000
                    ),
                    image_digest=self._image_digest(),
                    environment_lock_hash=self._env_lock_hash(),
                    runtime_version=self._runtime_version(),
                    limits=limits,
                    file_hashes={},
                )

            timed_out, exit_status = await self._wait_foreground(cid, limits)
            out = StreamAccumulator(limits.max_stdout_bytes).feed_file(
                os.path.join(io_dir, "stdout")
            )
            err = StreamAccumulator(limits.max_stderr_bytes).feed_file(
                os.path.join(io_dir, "stderr")
            )
            if timed_out:
                exit_code: int | None = None
                signal_code: int | None = 9
            elif exit_status >= 128 and exit_status <= 192:
                exit_code = None
                signal_code = exit_status - 128
            else:
                exit_code = exit_status
                signal_code = None
            hashes = self._store.hash_files(ws_dir, limits)
            return CommandResult(
                exit_code=exit_code,
                stdout=out.text,
                stderr=err.text,
                stdout_sha256=out.sha256,
                stderr_sha256=err.sha256,
                duration_ms=int(
                    (asyncio.get_running_loop().time() - started) * 1000
                ),
                image_digest=self._image_digest(),
                environment_lock_hash=self._env_lock_hash(),
                runtime_version=self._runtime_version(),
                signal=signal_code,
                timed_out=timed_out,
                stdout_truncated=out.truncated,
                stderr_truncated=err.truncated,
                limits=limits,
                file_hashes=hashes,
                io_hashes={
                    "stdout_full_bytes": str(out.total_bytes),
                    "stderr_full_bytes": str(err.total_bytes),
                },
            )
        finally:
            if not handed_off_to_background:
                await self._cleanup_container(cid)

    @staticmethod
    def _precreate_log(ws_dir: str, log_path: str) -> None:
        relative = WorkspacePath(log_path).value
        full = os.path.join(ws_dir, relative)
        parent = os.path.dirname(full)
        os.makedirs(parent, mode=0o777, exist_ok=True)
        os.chmod(parent, 0o777)
        with open(full, "a", encoding="utf-8"):
            pass
        os.chmod(full, 0o666)

    async def _create_and_start(
        self, cid: str, bundle_dir: str, cgroups_path: str, limits: CommandLimits
    ) -> None:
        create_out = await self._runner.run(
            self._builder.create_argv(cid, bundle_dir), timeout_seconds=30.0
        )
        if create_out.returncode != 0:
            raise RuntimeError(f"runsc create failed: {create_out.stderr[:500]}")
        cg_dir = Path(self._config.cgroup_mount) / cgroups_path.lstrip("/")
        if cg_dir.is_dir():
            for name, content in self._builder.cgroup_v2_files(limits).items():
                (cg_dir / name).write_text(content, encoding="utf-8")
        start_out = await self._runner.run(
            self._builder.start_argv(cid), timeout_seconds=30.0
        )
        if start_out.returncode != 0:
            raise RuntimeError(f"runsc start failed: {start_out.stderr[:500]}")

    async def _bounded_wait(self, cid: str) -> int:
        try:
            outcome = await asyncio.wait_for(
                self._runner.run(self._builder.wait_argv(cid), timeout_seconds=5.0),
                timeout=6.0,
            )
            return self._parse_exit_status(outcome)
        except Exception:
            return 137

    async def _wait_foreground(
        self, cid: str, limits: CommandLimits
    ) -> tuple[bool, int]:
        try:
            outcome = await asyncio.wait_for(
                self._runner.run(
                    self._builder.wait_argv(cid),
                    timeout_seconds=limits.walltime_seconds,
                ),
                timeout=limits.walltime_seconds + 0.5,
            )
            return False, self._parse_exit_status(outcome)
        except TimeoutError:
            with suppress(Exception):
                await self._runner.run(
                    self._builder.kill_argv(cid, 9), timeout_seconds=5.0
                )
            return True, await self._bounded_wait(cid)

    @staticmethod
    def _parse_exit_status(outcome: RunscOutcome) -> int:
        if outcome.returncode != 0:
            return 1
        try:
            payload = json.loads(outcome.stdout)
            return int(payload["exitStatus"])
        except (ValueError, KeyError, TypeError):
            return 1

    async def _supervise_background(
        self, workspace_id: str, cid: str, limits: CommandLimits
    ) -> None:
        budget = float(limits.background_hard_seconds) + 10.0
        try:
            await asyncio.wait_for(
                self._runner.run(
                    self._builder.wait_argv(cid), timeout_seconds=budget
                ),
                timeout=budget + 2.0,
            )
        except TimeoutError:
            with suppress(Exception):
                await self._runner.run(
                    self._builder.kill_argv(cid, 9), timeout_seconds=5.0
                )
            await self._bounded_wait(cid)
        except Exception:
            with suppress(Exception):
                await self._runner.run(
                    self._builder.kill_argv(cid, 9), timeout_seconds=5.0
                )
        finally:
            await self._cleanup_container(cid)

    async def _cleanup_container(self, cid: str) -> None:
        for cids in self._containers.values():
            cids.discard(cid)
        deleted = False
        try:
            outcome = await self._runner.run(
                self._builder.delete_argv(cid, force=False), timeout_seconds=10.0
            )
            deleted = outcome.returncode == 0
        except Exception:
            deleted = False
        if not deleted:
            with suppress(Exception):
                await self._runner.run(
                    self._builder.delete_argv(cid, force=True), timeout_seconds=10.0
                )
        scope = self._scopes.pop(cid, None)
        if scope is not None:
            with suppress(Exception):
                await scope.stop()
        run_root = os.path.join(self._config.bundle_root, "runs", cid)
        bundle_dir = os.path.join(self._config.bundle_root, "bundles", cid)
        shutil.rmtree(run_root, ignore_errors=True)
        shutil.rmtree(bundle_dir, ignore_errors=True)

    async def write_file(self, workspace_id: str, path: str, content: bytes) -> None:
        ws_dir = self.workspace_host_dir(workspace_id)
        await asyncio.to_thread(self._store.write, ws_dir, path, content)

    async def read_file(self, workspace_id: str, path: str) -> bytes:
        ws_dir = self.workspace_host_dir(workspace_id)
        return await asyncio.to_thread(self._store.read, ws_dir, path)

    async def destroy_workspace(self, workspace_id: str) -> None:
        cids = list(self._containers.pop(workspace_id, set()))
        tasks = self._background.pop(workspace_id, set())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for cid in cids:
            with suppress(Exception):
                await self._runner.run(
                    self._builder.kill_argv(cid, 9), timeout_seconds=5.0
                )
            await self._bounded_wait(cid)
            await self._cleanup_container(cid)
        parent = os.path.dirname(self.workspace_host_dir(workspace_id))
        shutil.rmtree(parent, ignore_errors=True)

    async def close(self) -> None:
        for workspace_id in tuple(set(self._containers) | set(self._background)):
            await self.destroy_workspace(workspace_id)
