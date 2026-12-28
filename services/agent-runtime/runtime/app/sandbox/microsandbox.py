from __future__ import annotations

import asyncio
import hashlib
import posixpath
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from microsandbox import (
    ExecEventType,
    Image,
    Network,
    PullPolicy,
    Rlimit,
    RootDisk,
    Sandbox,
    SecurityProfile,
    Stdin,
    version,
)

from runtime.app.sandbox.model import CommandLimits, CommandResult, WorkspacePath
from runtime.app.sandbox.process import (
    BACKGROUND_SUPERVISOR_SCRIPT,
    SANDBOX_ENV,
    ExitState,
    StreamAccumulator,
)

GUEST_USER = "10001:10001"
MIB = 1024 * 1024
MAX_HASHED_FILES = 10_000
KILL_GRACE_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class MicrosandboxConfig:
    """Outer microsandbox VM settings; never weakens security or pulls online."""

    image: str
    image_digest: str = ""
    environment_lock_hash: str = ""
    workdir: str = "/tmp"
    memory_bytes: int = 1024**3
    cpus: int = 2

    def __post_init__(self) -> None:
        if not isinstance(self.image, str) or not self.image.strip():
            raise ValueError("microsandbox image reference must not be empty")
        if not self.workdir.startswith("/") or ".." in self.workdir.split("/"):
            raise ValueError("microsandbox guest workdir must be an absolute safe path")
        if self.memory_bytes <= 0 or self.cpus <= 0:
            raise ValueError("microsandbox memory and cpus must be positive")


class MicrosandboxSandboxProvider:
    """microsandbox microVM adapter for SandboxProvider (never pauses or pulls).

    Security baseline: Network.none(), uid/gid 10001, SecurityProfile.RESTRICTED,
    PullPolicy.NEVER, read-only image layer with bounded managed root disk, zero
    host bind mounts, VM cpus/memory caps plus rlimits, env whitelist only, and
    exec_stream capture truncated at 64 KiB with full-stream SHA-256 and pipe
    draining. Never calls pause; destroys VMs on destroy_workspace / close.

    Supply-chain note: pinned microsandbox==0.8.7; ADR-0017 advisory re-check is
    part of the Beta release gate. Explicit top-level microsandbox import.
    """

    def __init__(
        self,
        config: MicrosandboxConfig,
        sandbox_factory: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        self._config = config
        self._factory = sandbox_factory or Sandbox.create
        self._sandboxes: dict[str, Any] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._background: dict[str, set[asyncio.Task[Any]]] = {}

    def _lock_for(self, workspace_id: str) -> asyncio.Lock:
        lock = self._locks.get(workspace_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[workspace_id] = lock
        return lock

    def _default_limits(self) -> CommandLimits:
        return CommandLimits(
            memory_bytes=self._config.memory_bytes, cpus=self._config.cpus
        )

    def _guest_cwd(self, limits: CommandLimits) -> str:
        base = self._config.workdir.rstrip("/") or "/tmp"
        if limits.workdir == ".":
            return base
        joined = posixpath.normpath(posixpath.join(base, limits.workdir))
        if not joined.startswith(base + "/"):
            raise ValueError("guest cwd escapes workspace root")
        return joined

    def _guest_file(self, path: str) -> str:
        relative = WorkspacePath(path).value
        base = self._config.workdir.rstrip("/") or "/tmp"
        return posixpath.join(base, relative)

    async def _get_sandbox(self, workspace_id: str, limits: CommandLimits) -> Any:
        existing = self._sandboxes.get(workspace_id)
        if existing is not None:
            return existing
        disk_mib = max(16, (limits.disk_quota_bytes + MIB - 1) // MIB)
        sandbox = await self._factory(
            f"draft-{workspace_id}",
            image=Image.oci(
                self._config.image, root_disk=RootDisk.managed(disk_mib)
            ),
            memory=limits.memory_bytes,
            cpus=limits.cpus,
            max_memory=limits.memory_bytes,
            max_cpus=limits.cpus,
            workdir=self._config.workdir,
            security=SecurityProfile.RESTRICTED,
            user=GUEST_USER,
            cmd=["/bin/sleep", "infinity"],
            env=dict(SANDBOX_ENV),
            pull_policy=PullPolicy.NEVER,
            network=Network.none(),
            volumes={},
            ephemeral=False,
            max_duration=None,
            idle_timeout=None,
            detached=False,
        )
        self._sandboxes[workspace_id] = sandbox
        return sandbox

    @staticmethod
    def _rlimits(limits: CommandLimits) -> list[Any]:
        return [
            Rlimit.cpu(limits.cpu_seconds),
            Rlimit.as_(soft=limits.memory_bytes, hard=limits.memory_bytes),
            Rlimit.nproc(limits.max_processes),
            Rlimit.fsize(limits.max_file_bytes),
        ]

    @staticmethod
    async def _pump(
        handle: Any,
        out: StreamAccumulator,
        err: StreamAccumulator,
        state: ExitState,
    ) -> None:
        while True:
            event = await handle.recv()
            if event is None:
                return
            kind = event.event_type
            if kind == ExecEventType.STDOUT and event.data:
                out.add(event.data)
            elif kind == ExecEventType.STDERR and event.data:
                err.add(event.data)
            elif kind == ExecEventType.EXITED:
                state.code = event.code
                return
            elif kind == ExecEventType.FAILED:
                state.code = event.code if event.code is not None else 1
                return

    async def _run_simple(
        self,
        sandbox: Any,
        argv: list[str],
        cwd: str,
        timeout: float = 30.0,
    ) -> int | None:
        handle = await sandbox.exec_stream(
            argv[0],
            argv[1:],
            cwd=cwd,
            user=GUEST_USER,
            env=dict(SANDBOX_ENV),
            tty=False,
            timeout=None,
            stdin=None,
        )
        out = StreamAccumulator(4096)
        err = StreamAccumulator(4096)
        state = ExitState()
        task = asyncio.create_task(self._pump(handle, out, err, state))
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except TimeoutError:
            with suppress(Exception):
                await handle.kill()
            raise
        return state.code

    async def _ensure_dir(self, sandbox: Any, guest_dir: str) -> None:
        code = await self._run_simple(sandbox, ["/bin/mkdir", "-p", guest_dir], "/tmp")
        if code != 0:
            raise RuntimeError(f"sandbox directory creation failed: {guest_dir}")

    async def exec(
        self, workspace_id: str, command: str, limits: CommandLimits
    ) -> CommandResult:
        started = time.monotonic()
        async with self._lock_for(workspace_id):
            sandbox = await self._get_sandbox(workspace_id, limits)
            guest_cwd = self._guest_cwd(limits)
            await self._ensure_dir(sandbox, guest_cwd)
            if limits.run_in_background:
                return await self._start_background(
                    sandbox, workspace_id, command, limits, guest_cwd, started
                )
            return await self._run_foreground(
                sandbox, workspace_id, command, limits, guest_cwd, started
            )

    async def _start_background(
        self,
        sandbox: Any,
        workspace_id: str,
        command: str,
        limits: CommandLimits,
        guest_cwd: str,
        started: float,
    ) -> CommandResult:
        log_guest = posixpath.join(guest_cwd, limits.background_log_path)
        await self._ensure_dir(sandbox, posixpath.dirname(log_guest))
        await self._run_simple(sandbox, ["/usr/bin/touch", log_guest], guest_cwd)
        handle = await sandbox.exec_stream(
            "/usr/local/bin/python3",
            [
                "-c",
                BACKGROUND_SUPERVISOR_SCRIPT,
                limits.background_log_path,
                str(limits.background_hard_seconds),
                command,
            ],
            cwd=guest_cwd,
            user=GUEST_USER,
            env=dict(SANDBOX_ENV),
            tty=False,
            rlimits=self._rlimits(limits),
            timeout=None,
            stdin=None,
        )
        budget = float(limits.background_hard_seconds) + KILL_GRACE_SECONDS * 2
        task = asyncio.create_task(self._drain_background(handle, budget))
        tasks = self._background.setdefault(workspace_id, set())
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        empty_hash = hashlib.sha256(b"").hexdigest()
        return CommandResult(
            exit_code=None,
            stdout="",
            stderr="",
            stdout_sha256=empty_hash,
            stderr_sha256=empty_hash,
            duration_ms=int((time.monotonic() - started) * 1000),
            image_digest=self._image_digest(),
            environment_lock_hash=self._env_lock_hash(),
            runtime_version=f"microsandbox/{version()}",
            limits=limits,
            file_hashes={},
        )

    async def _drain_background(self, handle: Any, budget: float) -> None:
        out = StreamAccumulator(1024)
        err = StreamAccumulator(1024)
        state = ExitState()
        try:
            await asyncio.wait_for(self._pump(handle, out, err, state), timeout=budget)
        except Exception:
            with suppress(Exception):
                await handle.kill()

    async def _run_foreground(
        self,
        sandbox: Any,
        workspace_id: str,
        command: str,
        limits: CommandLimits,
        guest_cwd: str,
        started: float,
    ) -> CommandResult:
        handle = await sandbox.exec_stream(
            "/bin/sh",
            ["-c", "exec </dev/null\n" + command],
            cwd=guest_cwd,
            user=GUEST_USER,
            env=dict(SANDBOX_ENV),
            tty=False,
            rlimits=self._rlimits(limits),
            timeout=None,
            stdin=None,
        )
        out = StreamAccumulator(limits.max_stdout_bytes)
        err = StreamAccumulator(limits.max_stderr_bytes)
        state = ExitState()
        pump_task = asyncio.create_task(self._pump(handle, out, err, state))
        timed_out = False
        try:
            await asyncio.wait_for(
                asyncio.shield(pump_task), timeout=limits.walltime_seconds
            )
        except TimeoutError:
            timed_out = True
            with suppress(Exception):
                await handle.kill()
            try:
                await asyncio.wait_for(
                    asyncio.shield(pump_task), timeout=KILL_GRACE_SECONDS
                )
            except TimeoutError:
                pump_task.cancel()
        except Exception:
            pump_task.cancel()
            with suppress(Exception):
                await handle.kill()
            raise
        if timed_out:
            exit_code: int | None = None
            signal_code: int | None = 9
        else:
            raw_code = state.code
            if raw_code is not None and raw_code < 0:
                exit_code = None
                signal_code = -raw_code
            else:
                exit_code = raw_code
                signal_code = None
        hashes = await self._collect_file_hashes(sandbox, self._config.workdir, limits)
        duration_ms = int((time.monotonic() - started) * 1000)
        return CommandResult(
            exit_code=exit_code,
            stdout=out.text,
            stderr=err.text,
            stdout_sha256=out.sha256,
            stderr_sha256=err.sha256,
            duration_ms=duration_ms,
            image_digest=self._image_digest(),
            environment_lock_hash=self._env_lock_hash(),
            runtime_version=f"microsandbox/{version()}",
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

    async def _collect_file_hashes(
        self, sandbox: Any, guest_root: str, limits: CommandLimits
    ) -> dict[str, str]:
        hashes: dict[str, str] = {}
        stack = [guest_root]
        max_files = min(limits.inode_quota, MAX_HASHED_FILES)
        byte_budget = limits.disk_quota_bytes
        while stack and len(hashes) < max_files:
            current = stack.pop()
            try:
                entries = await sandbox.fs.list(current)
            except Exception:
                continue
            for entry in sorted(entries, key=lambda item: item.path):
                kind = str(getattr(entry.kind, "value", entry.kind))
                if kind == "symlink":
                    continue
                if kind == "directory":
                    stack.append(entry.path)
                    continue
                if kind != "file" or len(hashes) >= max_files:
                    continue
                if entry.size > byte_budget:
                    continue
                data = await sandbox.fs.read(entry.path)
                byte_budget -= len(data)
                rel = posixpath.relpath(entry.path, guest_root)
                hashes[rel] = hashlib.sha256(data).hexdigest()
        return hashes

    async def write_file(self, workspace_id: str, path: str, content: bytes) -> None:
        relative = WorkspacePath(path).value
        limits = self._default_limits()
        if len(content) > limits.max_file_bytes:
            raise ValueError("草稿文件超过单文件大小配额")
        guest_file = self._guest_file(relative)
        async with self._lock_for(workspace_id):
            sandbox = await self._get_sandbox(workspace_id, limits)
            guest_cwd = self._guest_cwd(limits)
            await self._ensure_dir(sandbox, posixpath.dirname(guest_file))
            handle = await sandbox.exec_stream(
                "/bin/sh",
                ["-c", 'cat > "$1"', "_", guest_file],
                cwd=guest_cwd,
                user=GUEST_USER,
                env=dict(SANDBOX_ENV),
                tty=False,
                rlimits=self._rlimits(limits),
                timeout=None,
                stdin=Stdin.pipe(),
            )
            out = StreamAccumulator(1024)
            err = StreamAccumulator(1024)
            state = ExitState()
            pump_task = asyncio.create_task(self._pump(handle, out, err, state))
            sink = handle.take_stdin()
            if sink is None:
                pump_task.cancel()
                raise RuntimeError("sandbox stdin pipe is unavailable")
            await sink.write(content)
            await sink.close()
            await asyncio.wait_for(pump_task, timeout=60.0)
            if state.code != 0:
                raise RuntimeError("sandbox write_file failed in guest")

    async def read_file(self, workspace_id: str, path: str) -> bytes:
        relative = WorkspacePath(path).value
        guest_file = self._guest_file(relative)
        sandbox = self._sandboxes.get(workspace_id)
        if sandbox is None:
            raise FileNotFoundError(path)
        exists = await sandbox.fs.exists(guest_file)
        if not exists:
            raise FileNotFoundError(path)
        return await sandbox.fs.read(guest_file)

    async def destroy_workspace(self, workspace_id: str) -> None:
        sandbox = self._sandboxes.pop(workspace_id, None)
        self._locks.pop(workspace_id, None)
        tasks = self._background.pop(workspace_id, set())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if sandbox is not None:
            with suppress(Exception):
                await sandbox.kill()
            await sandbox.destroy(force=True)

    async def close(self) -> None:
        for workspace_id in tuple(set(self._sandboxes) | set(self._background)):
            await self.destroy_workspace(workspace_id)

    def _image_digest(self) -> str:
        return self._config.image_digest or f"ref:{self._config.image}"

    def _env_lock_hash(self) -> str:
        if self._config.environment_lock_hash:
            return self._config.environment_lock_hash
        return hashlib.sha256(self._config.image.encode("utf-8")).hexdigest()
