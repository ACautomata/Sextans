from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    internal_jwt_secret: str
    control_plane_url: str = "http://localhost:8000"
    required_scope: str = "mcp:collaboration"
    host: str = "0.0.0.0"
    port: int = 8008

    def __post_init__(self) -> None:
        if not self.internal_jwt_secret.strip():
            raise RuntimeError("a non-default INTERNAL_JWT_SECRET is required")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environ is None else environ
        allow_dev = env.get("ALLOW_DEV_DEFAULTS", "false").lower() == "true"
        secret = env.get("INTERNAL_JWT_SECRET")
        if not secret and allow_dev:
            secret = "dev-internal-jwt-secret"
        if not secret or (secret == "dev-internal-jwt-secret" and not allow_dev):
            raise RuntimeError("a non-default INTERNAL_JWT_SECRET is required")
        return cls(
            internal_jwt_secret=secret,
            control_plane_url=env.get("CONTROL_PLANE_URL", "http://localhost:8000"),
            required_scope=env.get("MCP_COLLABORATION_SCOPE", "mcp:collaboration"),
            host=env.get("HOST", "0.0.0.0"),
            port=int(env.get("PORT", "8008")),
        )
