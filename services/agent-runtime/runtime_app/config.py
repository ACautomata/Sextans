from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlparse

from sextans_llm_provider import ProviderSettings


@dataclass(frozen=True)
class Settings:
    database_url: str
    redis_url: str
    internal_jwt_secret: str
    llm: ProviderSettings
    fake_llm_delay_seconds: float = 0.02
    review_classifier_enabled: bool = True
    review_call_rate_limit: int = 30
    review_call_rate_window_seconds: int = 60
    fake_llm_script: str = ""
    llm_timeout_seconds: float = 60.0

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
            database_url=env.get(
                "DATABASE_URL",
                "postgresql://agent_runtime:agent_runtime@localhost:5432/sextans",
            ),
            redis_url=env.get("REDIS_URL", "redis://localhost:6379/0"),
            internal_jwt_secret=secret,
            llm=ProviderSettings.from_env(env),
            fake_llm_delay_seconds=float(env.get("FAKE_LLM_DELAY_SECONDS", "0.02")),
            review_classifier_enabled=env.get("REVIEW_CLASSIFIER_ENABLED", "true").lower()
            == "true",
            review_call_rate_limit=int(env.get("REVIEW_CALL_RATE_LIMIT", "30")),
            review_call_rate_window_seconds=int(
                env.get("REVIEW_CALL_RATE_WINDOW_SECONDS", "60")
            ),
            fake_llm_script=env.get("FAKE_LLM_SCRIPT", ""),
            llm_timeout_seconds=float(env.get("LLM_TIMEOUT_SECONDS", "60")),
        )

    def conninfo(self, schema: str) -> str:
        parsed = urlparse(self.database_url)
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
