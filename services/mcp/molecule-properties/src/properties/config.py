from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from sextans.common import DatabaseUrl


@dataclass(frozen=True)
class Settings:
    internal_jwt_secret: str
    database_url: str | None = None
    required_scope: str = "mcp:properties"
    host: str = "0.0.0.0"
    port: int = 8003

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
            internal_jwt_secret=secret,
            database_url=env.get("DATABASE_URL"),
            required_scope=env.get("MCP_PROPERTIES_SCOPE", "mcp:properties"),
            host=env.get("HOST", "0.0.0.0"),
            port=int(env.get("PORT", "8003")),
        )

    def conninfo(self) -> str:
        return DatabaseUrl.conninfo(self.database_url or "", "mcp_properties")
