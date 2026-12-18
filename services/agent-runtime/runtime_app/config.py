from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class Settings:
    database_url: str
    redis_url: str
    internal_jwt_secret: str
    fake_llm_delay_seconds: float
    review_classifier_enabled: bool = True
    review_call_rate_limit: int = 30
    review_call_rate_window_seconds: int = 60
    fake_llm_script: str = ""

    @classmethod
    def from_env(cls) -> Settings:
        allow_dev_defaults = os.environ.get("ALLOW_DEV_DEFAULTS", "false").lower() == "true"
        secret = os.environ.get("INTERNAL_JWT_SECRET")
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
            database_url=os.environ.get(
                "DATABASE_URL", "postgresql://agent_runtime:agent_runtime@localhost:5432/sextans"
            ),
            redis_url=os.environ.get("REDIS_URL", "redis://localhost:6379/0"),
            internal_jwt_secret=secret,
            fake_llm_delay_seconds=float(os.environ.get("FAKE_LLM_DELAY_SECONDS", "0.02")),
            review_classifier_enabled=os.environ.get("REVIEW_CLASSIFIER_ENABLED", "true").lower()
            == "true",
            review_call_rate_limit=int(os.environ.get("REVIEW_CALL_RATE_LIMIT", "30")),
            review_call_rate_window_seconds=int(
                os.environ.get("REVIEW_CALL_RATE_WINDOW_SECONDS", "60")
            ),
            fake_llm_script=os.environ.get("FAKE_LLM_SCRIPT", ""),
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
