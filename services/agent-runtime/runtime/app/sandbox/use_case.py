from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from uuid import uuid4

from runtime.app.sandbox.model import (
    DEFAULT_TIMEOUT_SECONDS,
    DRAFT_KIND,
    MAX_COMMAND_CHARS,
    MIN_TIMEOUT_SECONDS,
    CommandLimits,
    CommandResult,
    DraftSandboxConfig,
    FileDiff,
    SandboxScope,
    WorkspaceLease,
    WorkspacePath,
)
from runtime.app.sandbox.repository import SandboxProvider


class DraftSandboxService:
    """Orchestrates isolated, persistent draft workspaces behind SandboxProvider.

    Owns scope-to-workspace derivation, idle TTL eviction, workspace count cap,
    foreground/background business result shaping and audit hashes. Never emits
    ``pending`` and never treats draft output as formal numerical evidence.
    """

    def __init__(
        self,
        provider: SandboxProvider,
        config: DraftSandboxConfig | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._provider = provider
        self._config = config or DraftSandboxConfig()
        self._clock = clock or time.monotonic
        self._workspaces: dict[str, WorkspaceLease] = {}

    def workspace_id_for(self, scope: SandboxScope) -> str:
        return scope.workspace_id()

    async def reap_expired(self) -> tuple[str, ...]:
        now = self._clock()
        expired = tuple(
            workspace_id
            for workspace_id, lease in self._workspaces.items()
            if lease.is_idle_expired(now, self._config.ttl_seconds)
        )
        for workspace_id in expired:
            self._workspaces.pop(workspace_id, None)
            await self._provider.destroy_workspace(workspace_id)
        return expired

    async def run_command(
        self,
        scope: SandboxScope,
        command: str,
        timeout: int | None = None,
        run_in_background: bool = False,
    ) -> dict[str, object]:
        effective_timeout = self._validate_request(command, timeout, run_in_background)
        await self.reap_expired()
        workspace_id = scope.workspace_id()
        now = self._clock()
        previous = self._workspaces.get(workspace_id)
        if previous is None:
            await self._enforce_workspace_cap()
            lease = WorkspaceLease(workspace_id, now, now, {})
        else:
            lease = previous.touched(now)
        self._workspaces[workspace_id] = lease
        previous_hashes = dict(lease.file_hashes)

        log_path = (
            f"logs/draft-{uuid4().hex[:16]}.log" if run_in_background else None
        )
        limits = self._config.limits_for(effective_timeout, run_in_background, log_path)
        result = await self._provider.exec(workspace_id, command, limits)
        observed_now = self._clock()
        observed_hashes = (
            previous_hashes if run_in_background else result.file_hashes
        )
        self._workspaces[workspace_id] = (
            self._workspaces.get(workspace_id) or lease
        ).touched(observed_now, observed_hashes)
        diff = self._compute_diff(previous_hashes, observed_hashes)
        io_hashes = {
            **result.io_hashes,
            "command_sha256": hashlib.sha256(command.encode("utf-8")).hexdigest(),
            "workspace_files_sha256": hashlib.sha256(
                json.dumps(
                    result.file_hashes, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            ).hexdigest(),
        }
        return self._build_payload(
            command=command,
            run_in_background=run_in_background,
            log_path=limits.background_log_path if run_in_background else None,
            result=result,
            limits=limits,
            file_diff=diff,
            file_count=len(observed_hashes),
            io_hashes=io_hashes,
        )

    async def write_file(
        self, scope: SandboxScope, path: str, content: bytes | str
    ) -> None:
        relative = WorkspacePath(path).value
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        await self._provider.write_file(scope.workspace_id(), relative, data)

    async def read_file(self, scope: SandboxScope, path: str) -> bytes:
        relative = WorkspacePath(path).value
        return await self._provider.read_file(scope.workspace_id(), relative)

    async def destroy(self, scope: SandboxScope) -> None:
        workspace_id = scope.workspace_id()
        self._workspaces.pop(workspace_id, None)
        await self._provider.destroy_workspace(workspace_id)

    async def close(self) -> None:
        for workspace_id in tuple(self._workspaces):
            self._workspaces.pop(workspace_id, None)
            await self._provider.destroy_workspace(workspace_id)

    def _validate_request(
        self, command: object, timeout: object, run_in_background: object
    ) -> int:
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a non-empty string")
        if len(command) > MAX_COMMAND_CHARS:
            raise ValueError(f"command must not exceed {MAX_COMMAND_CHARS} characters")
        effective = DEFAULT_TIMEOUT_SECONDS if timeout is None else timeout
        if (
            isinstance(effective, bool)
            or not isinstance(effective, int)
            or not MIN_TIMEOUT_SECONDS <= effective <= self._config.max_timeout_seconds
        ):
            raise ValueError(
                f"timeout must be an integer between {MIN_TIMEOUT_SECONDS} "
                f"and {self._config.max_timeout_seconds}"
            )
        if not isinstance(run_in_background, bool):
            raise ValueError("run_in_background must be a boolean")
        return effective

    async def _enforce_workspace_cap(self) -> None:
        while len(self._workspaces) >= self._config.max_workspaces:
            oldest_id = min(
                self._workspaces,
                key=lambda key: self._workspaces[key].last_active_at,
            )
            self._workspaces.pop(oldest_id, None)
            await self._provider.destroy_workspace(oldest_id)

    @staticmethod
    def _compute_diff(
        previous: dict[str, str], current: dict[str, str]
    ) -> FileDiff:
        added = tuple(sorted(set(current) - set(previous)))
        removed = tuple(sorted(set(previous) - set(current)))
        modified = tuple(
            sorted(
                key
                for key in set(previous) & set(current)
                if previous[key] != current[key]
            )
        )
        return FileDiff(added=added, modified=modified, removed=removed)

    @staticmethod
    def _build_payload(
        *,
        command: str,
        run_in_background: bool,
        log_path: str | None,
        result: CommandResult,
        limits: CommandLimits,
        file_diff: FileDiff,
        file_count: int,
        io_hashes: dict[str, str],
    ) -> dict[str, object]:
        if run_in_background:
            summary = "草稿后台试跑已启动，输出持续写入工作区日志，仅供探索参考"
            message = (
                f"后台草稿试跑已在代码沙箱启动，日志路径：{log_path}。"
                f"后续命令可读取该日志；超过 {limits.background_hard_seconds} 秒硬墙钟会自动终止，"
                "不会进入等待队列也不会自动唤醒主会话，结果不作正式依据。"
            )
        elif result.timed_out:
            summary = "草稿试跑已超时终止，已返回已产出的部分输出，仅供探索参考"
            message = (
                f"草稿命令超过 {limits.walltime_seconds} 秒前台超时后已终止进程组，"
                "以下为终止前捕获的输出；该结果仅供探索，不能作为正式求解依据。"
            )
        elif result.exit_code != 0:
            summary = "草稿试跑已结束但退出码非零，结果仅供探索参考"
            message = "草稿试跑命令以非零退出码结束，请根据标准输出与标准错误排查后再试。"
        else:
            summary = "草稿试跑已完成，结果仅供探索参考"
            message = "草稿试跑正常结束；结果仅供建模探索参考，不能作为正式求解或报告依据。"
        if result.stdout_truncated or result.stderr_truncated:
            summary = summary + "（超长输出已截断）"
        return {
            "ok": True,
            "kind": DRAFT_KIND,
            "exploratory": True,
            "background": run_in_background,
            "timed_out": bool(result.timed_out),
            "exit_code": result.exit_code,
            "signal": result.signal,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "stdout_truncated": result.stdout_truncated,
            "stderr_truncated": result.stderr_truncated,
            "stdout_sha256": result.stdout_sha256,
            "stderr_sha256": result.stderr_sha256,
            "duration_ms": result.duration_ms,
            "image_digest": result.image_digest,
            "environment_lock_hash": result.environment_lock_hash,
            "runtime_version": result.runtime_version,
            "limits": limits.to_dict(),
            "log_path": log_path,
            "file_diff": file_diff.to_dict(),
            "file_count": file_count,
            "io_hashes": io_hashes,
            "command_sha256": io_hashes["command_sha256"],
            "summary": summary,
            "message": message,
        }
