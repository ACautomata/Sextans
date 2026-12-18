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

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            database_url=os.environ.get(
                "DATABASE_URL", "postgresql://agent_runtime:agent_runtime@localhost:5432/sextans"
            ),
            redis_url=os.environ.get("REDIS_URL", "redis://localhost:6379/0"),
            internal_jwt_secret=os.environ.get("INTERNAL_JWT_SECRET", "dev-internal-jwt-secret"),
            fake_llm_delay_seconds=float(os.environ.get("FAKE_LLM_DELAY_SECONDS", "0.02")),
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
