from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

from psycopg.conninfo import make_conninfo


class MemorySizeParser:
    """Parses memory size strings such as '2g', '512m' or plain MB integers."""

    def parse(self, raw: str | int | float) -> int:
        if isinstance(raw, (int, float)):
            value = float(raw)
            if value <= 0:
                raise ValueError(f"memory size must be positive: {raw!r}")
            return int(value)
        text = str(raw).strip().lower()
        if not text:
            raise ValueError("empty memory size")
        multiplier = 1.0
        digits = text
        for suffix in ("gib", "gb", "gi", "g"):
            if text.endswith(suffix):
                digits = text[: -len(suffix)]
                multiplier = 1024.0
                break
        else:
            for suffix in ("mib", "mb", "mi", "m"):
                if text.endswith(suffix):
                    digits = text[: -len(suffix)]
                    multiplier = 1.0
                    break
        value = float(digits) * multiplier
        if value <= 0:
            raise ValueError(f"memory size must be positive: {raw!r}")
        return int(value)


memory_size_parser = MemorySizeParser()


@dataclass(frozen=True)
class Settings:
    database_url: str
    internal_jwt_secret: str
    required_scope: str = "mcp:numerics"
    port: int = 8014
    control_plane_internal_url: str = "http://control-plane:8000"
    solver_backend: str = "worker_pool"
    solver_worker_token: str = ""
    solver_max_walltime_seconds: int = 600
    solver_default_walltime_seconds: int = 600
    solver_pool_cpus: float = 2.0
    solver_pool_memory_mb: int = 4096
    solver_default_cpus: float = 1.0
    solver_default_memory_mb: int = 1024
    solver_result_max_bytes: int = 1_048_576
    solver_inline_result_max_bytes: int = 262144
    solver_lease_seconds: float = 30.0
    solver_reconcile_interval_seconds: float = 5.0
    solver_delivery_interval_seconds: float = 0.5
    solver_delivery_base_backoff_seconds: float = 1.0
    solver_delivery_max_backoff_seconds: float = 30.0
    solver_image_digest: str = ""
    solver_environment_lock_hash: str = ""
    numerics_internal_url: str = "http://numerics:8014"
    solver_scratch_root: str = "/scratch"
    solver_long_poll_seconds: float = 5.0

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environ is None else environ
        secret = env.get("INTERNAL_JWT_SECRET", "")
        if not secret:
            if env.get("ALLOW_DEV_DEFAULTS", "false").lower() != "true":
                raise RuntimeError("INTERNAL_JWT_SECRET must be configured")
            secret = "dev-internal-jwt-secret"
        max_walltime = int(env.get("SOLVER_MAX_WALLTIME_SECONDS", "600"))
        default_walltime = int(
            env.get("SOLVER_DEFAULT_WALLTIME_SECONDS", str(max_walltime))
        )
        return cls(
            database_url=env.get(
                "NUMERICS_DATABASE_URL",
                env.get(
                    "DATABASE_URL",
                    "postgresql://mcp_numerics:mcp_numerics@localhost:5432/sextans",
                ),
            ),
            internal_jwt_secret=secret,
            required_scope=env.get("MCP_NUMERICS_SCOPE", "mcp:numerics"),
            port=int(env.get("PORT", "8014")),
            control_plane_internal_url=env.get(
                "CONTROL_PLANE_INTERNAL_URL", "http://control-plane:8000"
            ),
            solver_backend=env.get("SOLVER_BACKEND", "worker_pool"),
            solver_worker_token=env.get("SOLVER_WORKER_TOKEN", ""),
            solver_max_walltime_seconds=max_walltime,
            solver_default_walltime_seconds=default_walltime,
            solver_pool_cpus=float(env.get("SOLVER_WORKER_CPUS", "2")),
            solver_pool_memory_mb=memory_size_parser.parse(
                env.get("SOLVER_WORKER_MEM_LIMIT", "4096")
            ),
            solver_default_cpus=float(env.get("SOLVER_DEFAULT_CPUS", "1")),
            solver_default_memory_mb=int(env.get("SOLVER_DEFAULT_MEMORY_MB", "1024")),
            solver_result_max_bytes=int(env.get("SOLVER_RESULT_MAX_BYTES", "1048576")),
            solver_inline_result_max_bytes=int(
                env.get("SOLVER_INLINE_RESULT_MAX_BYTES", "262144")
            ),
            solver_lease_seconds=float(env.get("SOLVER_LEASE_SECONDS", "30")),
            solver_reconcile_interval_seconds=float(
                env.get("SOLVER_RECONCILE_INTERVAL_SECONDS", "5")
            ),
            solver_delivery_interval_seconds=float(
                env.get("SOLVER_DELIVERY_INTERVAL_SECONDS", "0.5")
            ),
            solver_delivery_base_backoff_seconds=float(
                env.get("SOLVER_DELIVERY_BASE_BACKOFF_SECONDS", "1")
            ),
            solver_delivery_max_backoff_seconds=float(
                env.get("SOLVER_DELIVERY_MAX_BACKOFF_SECONDS", "30")
            ),
            solver_image_digest=env.get("SOLVER_IMAGE_DIGEST", ""),
            solver_environment_lock_hash=env.get("SOLVER_ENVIRONMENT_LOCK_HASH", ""),
            numerics_internal_url=env.get(
                "NUMERICS_INTERNAL_URL", "http://numerics:8014"
            ),
            solver_scratch_root=env.get("SOLVER_SCRATCH_ROOT", "/scratch"),
            solver_long_poll_seconds=float(env.get("SOLVER_LONG_POLL_SECONDS", "5")),
        )

    def conninfo(self) -> str:
        parsed = urlparse(self.database_url)
        return make_conninfo(
            host=parsed.hostname or "localhost",
            port=parsed.port or 5432,
            dbname=unquote(parsed.path.lstrip("/")),
            user=unquote(parsed.username or ""),
            password=unquote(parsed.password or ""),
            options="-c search_path=mcp_numerics",
        )
