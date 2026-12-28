from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast
from urllib.parse import unquote, urlparse

from psycopg.conninfo import make_conninfo

ArchiveSearchMode = Literal["bigram", "pg_trgm"]
ARCHIVE_SEARCH_MODES: frozenset[str] = frozenset({"bigram", "pg_trgm"})


@dataclass(frozen=True)
class Settings:
    database_url: str
    internal_jwt_secret: str
    required_scope: str = "mcp:memory"
    control_plane_url: str = "http://control-plane:8000"
    archive_search_mode: ArchiveSearchMode = "bigram"

    def __post_init__(self) -> None:
        if self.archive_search_mode not in ARCHIVE_SEARCH_MODES:
            raise ValueError(
                "archive_search_mode must be 'bigram' or 'pg_trgm', "
                f"got {self.archive_search_mode!r}"
            )

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environ is None else environ
        secret = env.get("INTERNAL_JWT_SECRET", "")
        if not secret:
            if env.get("ALLOW_DEV_DEFAULTS", "false").lower() != "true":
                raise RuntimeError("INTERNAL_JWT_SECRET must be configured")
            secret = "dev-internal-jwt-secret"
        mode = cast(ArchiveSearchMode, env.get("MEMORY_ARCHIVE_SEARCH_MODE", "bigram"))
        return cls(
            database_url=env.get(
                "MEMORY_DATABASE_URL",
                env.get(
                    "DATABASE_URL", "postgresql://mcp_memory:mcp_memory@localhost:5432/sextans"
                ),
            ),
            internal_jwt_secret=secret,
            required_scope=env.get("MCP_MEMORY_SCOPE", "mcp:memory"),
            control_plane_url=env.get("CONTROL_PLANE_URL", "http://control-plane:8000"),
            archive_search_mode=mode,
        )

    def conninfo(self) -> str:
        parsed = urlparse(self.database_url)
        return make_conninfo(
            host=parsed.hostname or "localhost",
            port=parsed.port or 5432,
            dbname=unquote(parsed.path.lstrip("/")),
            user=unquote(parsed.username or ""),
            password=unquote(parsed.password or ""),
            options="-c search_path=mcp_memory",
        )
