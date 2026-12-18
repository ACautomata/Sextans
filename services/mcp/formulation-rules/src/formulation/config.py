from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlparse

from sextans_common import DEMO_TENANT_ID

DEFAULT_DATABASE_URL = "postgresql://mcp_formulation:mcp_formulation@localhost:5432/sextans"


class DatabaseUrl:
    """Converts a PostgreSQL URL into a libpq conninfo string for a schema."""

    @staticmethod
    def conninfo(database_url: str, schema: str = "mcp_formulation") -> str:
        parsed = urlparse(database_url)
        return " ".join(
            [
                f"host={parsed.hostname or 'localhost'}",
                f"port={parsed.port or 5432}",
                f"dbname={parsed.path.lstrip('/')}",
                f"user={parsed.username or ''}",
                f"password={parsed.password or ''}",
                f"options='-c search_path={schema}'",
            ]
        )


@dataclass(frozen=True)
class Settings:
    database_url: str
    internal_jwt_secret: str
    required_scope: str = "mcp:formulation"
    host: str = "0.0.0.0"
    port: int = 8005
    seed_tenant_id: str = DEMO_TENANT_ID

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environ is None else environ
        allow_dev_defaults = env.get("ALLOW_DEV_DEFAULTS", "false").lower() == "true"
        secret = env.get("INTERNAL_JWT_SECRET")
        if not secret:
            if not allow_dev_defaults:
                raise RuntimeError(
                    "INTERNAL_JWT_SECRET must be set unless ALLOW_DEV_DEFAULTS is true"
                )
            secret = "dev-internal-jwt-secret"
        if not allow_dev_defaults and secret == "dev-internal-jwt-secret":
            raise RuntimeError(
                "INTERNAL_JWT_SECRET must not use the dev default unless ALLOW_DEV_DEFAULTS is true"
            )
        return cls(
            database_url=env.get("DATABASE_URL", DEFAULT_DATABASE_URL),
            internal_jwt_secret=secret,
            required_scope=env.get("MCP_FORMULATION_SCOPE", "mcp:formulation"),
            host=env.get("HOST", "0.0.0.0"),
            port=int(env.get("PORT", "8005")),
            seed_tenant_id=env.get("SEED_TENANT_ID", DEMO_TENANT_ID),
        )

    def conninfo(self) -> str:
        return DatabaseUrl.conninfo(self.database_url)
