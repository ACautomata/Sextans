from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field, replace
from typing import Any

DRAFT_KIND = "draft_smoke"
BASH_TOOL_NAME = "Bash"
SANDBOX_SERVER_LABEL = "sandbox-bash"
MAX_COMMAND_CHARS = 20_000
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 120
DEFAULT_TIMEOUT_SECONDS = 60
DEFAULT_STREAM_LIMIT_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class WorkspacePath:
    """A validated sandbox-relative POSIX path that cannot traverse outside the workspace."""

    value: str
    allow_dot: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.value, str):
            raise ValueError("path must be a string")
        raw = self.value.strip()
        if not raw or "\x00" in raw or "\\" in raw:
            raise ValueError(f"invalid relative path: {self.value!r}")
        if raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":"):
            raise ValueError(f"absolute path is not allowed in workspace: {self.value!r}")
        parts: list[str] = []
        for segment in raw.split("/"):
            if segment in ("", "."):
                continue
            if segment == "..":
                raise ValueError(f"parent traversal is not allowed: {self.value!r}")
            parts.append(segment)
        normalized = "/".join(parts)
        if not normalized:
            if self.allow_dot and raw == ".":
                normalized = "."
            else:
                raise ValueError(f"path must name a file or relative directory: {self.value!r}")
        object.__setattr__(self, "value", normalized)


@dataclass(frozen=True, slots=True)
class SandboxScope:
    """Execution identity from which an isolated draft workspace identifier is derived."""

    tenant_id: str
    session_id: str
    actor_kind: str = "main_assistant"
    actor_id: str = "main"
    execution_id: str | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("tenant_id", self.tenant_id),
            ("session_id", self.session_id),
            ("actor_kind", self.actor_kind),
            ("actor_id", self.actor_id),
        ):
            if not isinstance(value, str) or not value.strip() or "\x00" in value:
                raise ValueError(f"scope field {name} must be a non-empty string")

    def workspace_id(self) -> str:
        if self.actor_kind == "main_assistant":
            canonical = f"{self.tenant_id}\x00{self.session_id}\x00main"
        else:
            canonical = (
                f"{self.tenant_id}\x00{self.session_id}\x00{self.actor_kind}"
                f"\x00{self.actor_id}\x00{self.execution_id or self.actor_id}"
            )
        return "ws-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class CommandLimits:
    """Sandbox and subprocess resource limits applied to one draft execution."""

    walltime_seconds: int = DEFAULT_TIMEOUT_SECONDS
    cpu_seconds: int = DEFAULT_TIMEOUT_SECONDS
    memory_bytes: int = 1024**3
    max_processes: int = 128
    max_file_bytes: int = 16 * 1024**2
    max_stdout_bytes: int = DEFAULT_STREAM_LIMIT_BYTES
    max_stderr_bytes: int = DEFAULT_STREAM_LIMIT_BYTES
    disk_quota_bytes: int = 512 * 1024**2
    inode_quota: int = 10_000
    workdir: str = "."
    cpus: int = 2
    run_in_background: bool = False
    background_hard_seconds: int = MAX_TIMEOUT_SECONDS
    background_log_path: str = "logs/draft.log"

    def __post_init__(self) -> None:
        if (
            isinstance(self.walltime_seconds, bool)
            or not isinstance(self.walltime_seconds, int)
            or not MIN_TIMEOUT_SECONDS <= self.walltime_seconds <= MAX_TIMEOUT_SECONDS
        ):
            raise ValueError("walltime_seconds must be an integer between 1 and 120")
        for name in (
            "cpu_seconds",
            "memory_bytes",
            "max_processes",
            "max_file_bytes",
            "max_stdout_bytes",
            "max_stderr_bytes",
            "disk_quota_bytes",
            "inode_quota",
            "cpus",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if (
            isinstance(self.background_hard_seconds, bool)
            or not isinstance(self.background_hard_seconds, int)
            or not MIN_TIMEOUT_SECONDS <= self.background_hard_seconds <= MAX_TIMEOUT_SECONDS
        ):
            raise ValueError("background_hard_seconds must be an integer between 1 and 120")
        if not isinstance(self.run_in_background, bool):
            raise ValueError("run_in_background must be a boolean")
        workdir = WorkspacePath(self.workdir, allow_dot=True).value
        log_path = WorkspacePath(self.background_log_path).value
        object.__setattr__(self, "workdir", workdir)
        object.__setattr__(self, "background_log_path", log_path)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Outcome of one sandbox command, exchanged across the SandboxProvider port."""

    exit_code: int | None
    stdout: str
    stderr: str
    stdout_sha256: str
    stderr_sha256: str
    duration_ms: int
    image_digest: str
    environment_lock_hash: str
    runtime_version: str
    signal: int | None = None
    timed_out: bool = False
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    limits: CommandLimits = field(default_factory=CommandLimits)
    file_hashes: dict[str, str] = field(default_factory=dict)
    io_hashes: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.duration_ms < 0:
            raise ValueError("duration_ms must be non-negative")


@dataclass(frozen=True, slots=True)
class DraftSandboxConfig:
    """Workspace TTL, concurrency and resource ceilings for draft smoke executions."""

    ttl_seconds: float = 24 * 60 * 60
    default_timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    max_timeout_seconds: int = MAX_TIMEOUT_SECONDS
    background_hard_seconds: int = MAX_TIMEOUT_SECONDS
    memory_bytes: int = 1024**3
    cpus: int = 2
    max_processes: int = 128
    max_file_bytes: int = 16 * 1024**2
    max_stdout_bytes: int = DEFAULT_STREAM_LIMIT_BYTES
    max_stderr_bytes: int = DEFAULT_STREAM_LIMIT_BYTES
    disk_quota_bytes: int = 512 * 1024**2
    inode_quota: int = 10_000
    max_workspaces: int = 64

    def __post_init__(self) -> None:
        if not isinstance(self.ttl_seconds, (int, float)) or self.ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if (
            isinstance(self.max_timeout_seconds, bool)
            or not isinstance(self.max_timeout_seconds, int)
            or not MIN_TIMEOUT_SECONDS <= self.max_timeout_seconds <= MAX_TIMEOUT_SECONDS
        ):
            raise ValueError("max_timeout_seconds must be an integer in [1, 120]")
        if (
            isinstance(self.default_timeout_seconds, bool)
            or not isinstance(self.default_timeout_seconds, int)
            or not MIN_TIMEOUT_SECONDS <= self.default_timeout_seconds <= self.max_timeout_seconds
        ):
            raise ValueError("default_timeout_seconds must be within [1, max_timeout_seconds]")
        if (
            isinstance(self.background_hard_seconds, bool)
            or not isinstance(self.background_hard_seconds, int)
            or not MIN_TIMEOUT_SECONDS <= self.background_hard_seconds <= self.max_timeout_seconds
        ):
            raise ValueError("background_hard_seconds must be within [1, max_timeout_seconds]")
        if (
            isinstance(self.max_workspaces, bool)
            or not isinstance(self.max_workspaces, int)
            or self.max_workspaces < 1
        ):
            raise ValueError("max_workspaces must be a positive integer")

    def limits_for(
        self,
        timeout: int,
        run_in_background: bool,
        log_path: str | None = None,
    ) -> CommandLimits:
        return CommandLimits(
            walltime_seconds=timeout,
            cpu_seconds=timeout,
            memory_bytes=self.memory_bytes,
            max_processes=self.max_processes,
            max_file_bytes=self.max_file_bytes,
            max_stdout_bytes=self.max_stdout_bytes,
            max_stderr_bytes=self.max_stderr_bytes,
            disk_quota_bytes=self.disk_quota_bytes,
            inode_quota=self.inode_quota,
            cpus=self.cpus,
            run_in_background=run_in_background,
            background_hard_seconds=self.background_hard_seconds,
            background_log_path=log_path or "logs/draft.log",
        )


@dataclass(frozen=True, slots=True)
class WorkspaceLease:
    """Tracks idle lifetime and last observed file hashes for one derived workspace."""

    workspace_id: str
    created_at: float
    last_active_at: float
    file_hashes: dict[str, str] = field(default_factory=dict)

    def is_idle_expired(self, now: float, ttl_seconds: float) -> bool:
        return (now - self.last_active_at) >= ttl_seconds

    def touched(
        self, now: float, file_hashes: dict[str, str] | None = None
    ) -> WorkspaceLease:
        return replace(
            self,
            last_active_at=now,
            file_hashes=dict(self.file_hashes if file_hashes is None else file_hashes),
        )


@dataclass(frozen=True, slots=True)
class FileDiff:
    """Relative-path diff between two observed draft workspace manifests."""

    added: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "added": list(self.added),
            "modified": list(self.modified),
            "removed": list(self.removed),
        }
