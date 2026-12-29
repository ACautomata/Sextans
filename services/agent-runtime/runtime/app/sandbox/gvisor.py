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
    GUEST_WORKSPACE_WRAPPER_SCRIPT,
    SANDBOX_ENV,
    StreamAccumulator,
)

MIB = 1024 * 1024
MAX_HASHED_FILES = 10_000
MAX_MANIFEST_BYTES = 8 * MIB
MAX_SYNC_MANIFEST_ENTRIES = 65_536
MAX_SYNC_PATH_CHARS = 1024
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


class RunscRunner(Protocol):
    """Port for executing runsc/systemd CLI vectors without shell string evaluation."""

    async def run(
        self, argv: Sequence[str], timeout_seconds: float | None = None
    ) -> RunscOutcome: ...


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

    def scope_argv(
        self,
        cid: str,
        wall_seconds: int,
        command: Sequence[str],
        unit_tag: str = "run",
    ) -> list[str]:
        cmd = [str(token) for token in command]
        if not cmd or cmd[0] != self._config.runsc_path:
            raise ValueError("systemd scope must execute the pinned runsc lifecycle")
        safe_tag = "".join(
            ch.lower() if (ch.isalnum() or ch == "-") else "-" for ch in unit_tag
        ) or "run"
        return [
            "systemd-run",
            "--scope",
            f"--unit=sextans-draft-{cid}-{safe_tag}",
            "--property=Delegate=yes",
            "--property=KillMode=control-group",
            f"--property=RuntimeMaxSec={int(wall_seconds) + 30}",
            "--quiet",
            "--collect",
            "--",
            *cmd,
        ]

    def log_bind(
        self, limits: CommandLimits, workspace_dir: str
    ) -> tuple[str, str] | None:
        """Host log directory bind mounted over tmpfs for live log tailing."""
        if not limits.run_in_background:
            return None
        log_parent = posixpath.dirname(limits.background_log_path)
        if log_parent in ("", ".", "/"):
            log_parent = "."
        source = os.path.abspath(os.path.join(workspace_dir, log_parent))
        return "/draft-logs", source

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
        log_guest_file = (
            posixpath.join("/draft-logs", posixpath.basename(limits.background_log_path))
            if limits.run_in_background
            else ""
        )
        background_log_rel = (
            limits.background_log_path if limits.run_in_background else ""
        )
        inner_args = [
            "/usr/local/bin/python3",
            "-c",
            GUEST_WORKSPACE_WRAPPER_SCRIPT,
            "/seed",
            "/workspace",
            "/io",
            limits.workdir,
            str(limits.max_file_bytes),
            str(limits.disk_quota_bytes),
            str(limits.inode_quota),
            "1" if limits.run_in_background else "0",
            log_guest_file,
            str(limits.background_hard_seconds),
            background_log_rel,
            command,
        ]
        process_args = [
            "/bin/sh",
            "-c",
            'exec "$@" </dev/null >/io/stdout 2>/io/stderr',
            "_",
            *inner_args,
        ]
        mounts: list[dict[str, object]] = [
            {
                "destination": "/workspace",
                "type": "tmpfs",
                "source": "tmpfs",
                "options": [
                    "rw",
                    "nosuid",
                    "nodev",
                    "mode=1777",
                    f"size={limits.disk_quota_bytes}",
                    f"nr_inodes={limits.inode_quota}",
                ],
            },
            {
                "destination": "/seed",
                "type": "bind",
                "source": os.path.abspath(workspace_dir),
                "options": ["bind", "ro", "nosuid", "nodev"],
            },
            {
                "destination": "/io",
                "type": "bind",
                "source": io_dir,
                "options": ["bind", "rw", "nosuid", "nodev", "noexec"],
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
                    f"nr_inodes={limits.inode_quota}",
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
        ]
        log_mount = self.log_bind(limits, workspace_dir)
        if log_mount is not None:
            mounts.append(
                {
                    "destination": log_mount[0],
                    "type": "bind",
                    "source": log_mount[1],
                    "options": ["rbind", "rw", "nosuid", "nodev", "noexec"],
                }
            )
        return {
            "ociVersion": "1.0.2",
            "root": {
                "path": os.path.abspath(self._config.template_rootfs),
                "readonly": True,
            },
            "process": {
                "args": process_args,
                "cwd": "/workspace",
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
            "mounts": mounts,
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

    def read(self, root_dir: str, path: str, max_bytes: int | None = None) -> bytes:
        limit = (
            self._max_file_bytes
            if max_bytes is None
            else min(max_bytes, self._max_file_bytes)
        )
        if limit < 0:
            raise ValueError("读取字节上限不能为负")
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
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=fds[-1],
                )
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("目标文件是符号链接，拒绝读取") from exc
                raise
            st = os.fstat(leaf_fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("只允许读取常规文件")
            if st.st_size > limit:
                raise ValueError("文件超过读取字节上限，拒绝分配或读取")
            chunks: list[bytes] = []
            total = 0
            while total <= limit:
                chunk = os.read(leaf_fd, min(65536, limit + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > limit:
                    raise ValueError("文件在读取期间增长并超过字节上限")
            return b"".join(chunks)
        finally:
            if leaf_fd is not None:
                with suppress(OSError):
                    os.close(leaf_fd)
            self._close_fds(fds)

    def unlink(self, root_dir: str, path: str) -> None:
        relative = WorkspacePath(path).value
        if not os.path.isdir(root_dir):
            return
        parts = relative.split("/")
        try:
            fds = self._open_parents(root_dir, parts, create=False)
        except FileNotFoundError:
            return
        try:
            with suppress(FileNotFoundError, IsADirectoryError):
                os.unlink(parts[-1], dir_fd=fds[-1])
        finally:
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

    Every runsc lifecycle CLI call (create, start, wait, kill, delete) executes
    inside a systemd-run Delegate=yes scope. Writable /workspace is a tmpfs with
    kernel size and nr_inodes limits reconciled with the persistent host store
    under the same disk/inode quotas. Container cgroup v2 controller files must
    exist and verify before start (missing delegation fails closed). Container
    lifecycle: create -> start -> monotonic runsc wait with timeout kill via
    runsc kill SIGKILL -> bounded wait -> delete with force fallback.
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
        self._scope_seq = 0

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

        log_mount = self._builder.log_bind(limits, ws_dir)
        if log_mount is not None:
            os.makedirs(log_mount[1], mode=0o777, exist_ok=True)
            os.chmod(log_mount[1], 0o777)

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

        handed_off_to_background = False
        try:
            await self._create_and_start(cid, bundle_dir, cgroups_path, limits)
            if limits.run_in_background:
                task = asyncio.create_task(
                    self._supervise_background(
                        workspace_id, cid, limits, ws_dir, io_dir, wall_budget
                    )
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
            self._apply_workspace_sync(ws_dir, io_dir, limits)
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

    async def _run_scoped(
        self,
        cid: str,
        argv: list[str],
        wall_seconds: int,
        timeout_seconds: float,
    ) -> RunscOutcome:
        self._scope_seq += 1
        scoped = self._builder.scope_argv(
            cid, wall_seconds, argv, str(self._scope_seq)
        )
        return await self._runner.run(scoped, timeout_seconds=timeout_seconds)

    async def _create_and_start(
        self, cid: str, bundle_dir: str, cgroups_path: str, limits: CommandLimits
    ) -> None:
        create_out = await self._run_scoped(
            cid,
            self._builder.create_argv(cid, bundle_dir),
            limits.walltime_seconds,
            30.0,
        )
        if create_out.returncode != 0:
            raise RuntimeError(f"runsc create failed: {create_out.stderr[:500]}")
        cg_dir = Path(self._config.cgroup_mount) / cgroups_path.lstrip("/")
        if not cg_dir.is_dir():
            raise RuntimeError(
                f"gVisor delegated cgroup directory unavailable: {cg_dir}"
            )
        for name, content in self._builder.cgroup_v2_files(limits).items():
            target = cg_dir / name
            if not target.is_file():
                raise RuntimeError(
                    f"gVisor cgroup v2 controller file missing: {target}"
                )
            target.write_text(content, encoding="utf-8")
            if target.read_text(encoding="utf-8").strip() != content.strip():
                raise RuntimeError(
                    f"gVisor cgroup v2 limit not applied: {target}"
                )
        start_out = await self._run_scoped(
            cid, self._builder.start_argv(cid), limits.walltime_seconds, 30.0
        )
        if start_out.returncode != 0:
            raise RuntimeError(f"runsc start failed: {start_out.stderr[:500]}")

    async def _bounded_wait(self, cid: str, wall_seconds: int = 30) -> int:
        try:
            outcome = await asyncio.wait_for(
                self._run_scoped(
                    cid, self._builder.wait_argv(cid), wall_seconds, 5.0
                ),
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
                self._run_scoped(
                    cid,
                    self._builder.wait_argv(cid),
                    limits.walltime_seconds,
                    limits.walltime_seconds,
                ),
                timeout=limits.walltime_seconds + 0.5,
            )
            return False, self._parse_exit_status(outcome)
        except TimeoutError:
            with suppress(Exception):
                await self._run_scoped(
                    cid, self._builder.kill_argv(cid, 9), limits.walltime_seconds, 5.0
                )
            return True, await self._bounded_wait(cid, limits.walltime_seconds)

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
        self,
        workspace_id: str,
        cid: str,
        limits: CommandLimits,
        ws_dir: str,
        io_dir: str,
        wall_seconds: int,
    ) -> None:
        budget = float(limits.background_hard_seconds) + 10.0
        try:
            await asyncio.wait_for(
                self._run_scoped(
                    cid, self._builder.wait_argv(cid), wall_seconds, budget
                ),
                timeout=budget + 2.0,
            )
        except TimeoutError:
            with suppress(Exception):
                await self._run_scoped(
                    cid, self._builder.kill_argv(cid, 9), wall_seconds, 5.0
                )
            await self._bounded_wait(cid, wall_seconds)
        except Exception:
            with suppress(Exception):
                await self._run_scoped(
                    cid, self._builder.kill_argv(cid, 9), wall_seconds, 5.0
                )
        finally:
            with suppress(Exception):
                self._apply_workspace_sync(ws_dir, io_dir, limits)
            await self._cleanup_container(cid)

    def _manifest_paths(
        self, io_dir: str, name: str, *, key: str | None, max_entries: int
    ) -> tuple[list[str], list[str], bool]:
        """Reads bounded (files, seen, complete) manifest lists from sync dir."""
        try:
            raw = self._store.read(io_dir, name, max_bytes=MAX_MANIFEST_BYTES)
        except (OSError, ValueError):
            return [], [], False
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            return [], [], False
        cap = max(0, min(max_entries, MAX_SYNC_MANIFEST_ENTRIES))

        def clean_paths(value: object) -> list[str]:
            if not isinstance(value, list):
                return []
            return [
                item
                for item in value[:cap]
                if isinstance(item, str) and len(item) <= MAX_SYNC_PATH_CHARS
            ]

        if key is None:
            if not isinstance(data, list):
                return [], [], False
            return clean_paths(data), [], True
        if not isinstance(data, dict):
            return [], [], False
        if not isinstance(data.get(key), list) or not isinstance(data.get("seen"), list):
            return [], [], False
        return (
            clean_paths(data[key]),
            clean_paths(data["seen"]),
            data.get("complete") is True,
        )

    def _apply_workspace_sync(
        self, ws_dir: str, io_dir: str, limits: CommandLimits
    ) -> None:
        sync_dir = os.path.join(io_dir, "workspace-out")
        if not os.path.isdir(sync_dir):
            return
        max_entries = min(max(limits.inode_quota, 1), MAX_SYNC_MANIFEST_ENTRIES)
        files, seen, complete = self._manifest_paths(
            io_dir, "synced.json", key="files", max_entries=max_entries
        )
        if not files and not seen and not complete:
            return
        existing_sizes: dict[str, int] = {}
        for dirpath, dirnames, filenames in os.walk(
            ws_dir, topdown=True, followlinks=False
        ):
            dirnames[:] = [
                name
                for name in dirnames
                if not os.path.islink(os.path.join(dirpath, name))
            ]
            for name in filenames:
                full = os.path.join(dirpath, name)
                if os.path.islink(full):
                    continue
                try:
                    rel_key = os.path.relpath(full, ws_dir).replace(os.sep, "/")
                    existing_sizes[rel_key] = os.lstat(full).st_size
                except OSError:
                    continue
        used_bytes = sum(existing_sizes.values())
        used_count = len(existing_sizes)
        applied_paths: set[str] = set()
        reserved_log = limits.background_log_path if limits.run_in_background else None
        for raw_rel in sorted(files):
            try:
                rel = WorkspacePath(raw_rel).value
            except ValueError:
                continue
            if reserved_log is not None and rel == reserved_log:
                continue
            if rel in applied_paths:
                continue
            applied_paths.add(rel)
            in_existing = rel in existing_sizes
            old_size = existing_sizes.get(rel, 0) if in_existing else 0
            new_count = used_count if in_existing else used_count + 1
            if new_count > limits.inode_quota:
                continue
            remaining_disk = limits.disk_quota_bytes - (used_bytes - old_size)
            if remaining_disk < 0:
                continue
            read_cap = min(limits.max_file_bytes, remaining_disk)
            try:
                data = self._store.read(sync_dir, rel, max_bytes=read_cap)
            except (ValueError, OSError):
                continue
            try:
                self._store.write(ws_dir, rel, data)
            except (ValueError, OSError):
                continue
            used_bytes = used_bytes - old_size + len(data)
            used_count = new_count
            existing_sizes[rel] = len(data)
        if not complete:
            return
        seeded, _s, _c = self._manifest_paths(
            io_dir, "seeded.json", key=None, max_entries=max_entries
        )
        seen_set = {
            WorkspacePath(item).value
            for item in seen
            if self._safe_relative(item)
        }
        for raw_rel in seeded:
            if not self._safe_relative(raw_rel):
                continue
            rel = WorkspacePath(raw_rel).value
            if rel in seen_set:
                continue
            with suppress(ValueError, OSError):
                self._store.unlink(ws_dir, rel)

    @staticmethod
    def _safe_relative(path: str) -> bool:
        try:
            WorkspacePath(path)
        except ValueError:
            return False
        return True

    async def _cleanup_container(self, cid: str) -> None:
        for cids in self._containers.values():
            cids.discard(cid)
        deleted = False
        try:
            outcome = await self._run_scoped(
                cid, self._builder.delete_argv(cid, force=False), 60, 10.0
            )
            deleted = outcome.returncode == 0
        except Exception:
            deleted = False
        if not deleted:
            with suppress(Exception):
                await self._run_scoped(
                    cid, self._builder.delete_argv(cid, force=True), 60, 10.0
                )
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
                await self._run_scoped(
                    cid, self._builder.kill_argv(cid, 9), 30, 5.0
                )
            await self._bounded_wait(cid)
            await self._cleanup_container(cid)
        parent = os.path.dirname(self.workspace_host_dir(workspace_id))
        shutil.rmtree(parent, ignore_errors=True)

    async def close(self) -> None:
        for workspace_id in tuple(set(self._containers) | set(self._background)):
            await self.destroy_workspace(workspace_id)
