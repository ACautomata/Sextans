from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlparse

from sextans_llm_provider import ProviderSettings

DEFAULT_DATABASE_URL = "postgresql://mcp_knowledge:mcp_knowledge@localhost:5432/sextans"


class DatabaseUrl:
    """Converts a PostgreSQL URL into a libpq conninfo string for a schema."""

    @staticmethod
    def conninfo(database_url: str, schema: str = "mcp_knowledge") -> str:
        parsed = urlparse(database_url)
        return " ".join(
            [
                f"host={parsed.hostname or 'localhost'}",
                f"port={parsed.port or 5432}",
                f"dbname={parsed.path.lstrip('/')}",
                f"user={parsed.username or ''}",
                f"password={parsed.password or ''}",
                f"options='-c search_path={schema},public'",
            ]
        )


@dataclass(frozen=True)
class ServerSettings:
    host: str = "0.0.0.0"
    port: int = 8003
    required_scope: str = "mcp:knowledge"


@dataclass(frozen=True)
class StorageSettings:
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_bucket: str = "corpus"
    minio_secure: bool = False


@dataclass(frozen=True)
class RetrievalSettings:
    low_confidence_threshold: float = 0.35
    fallback_enabled: bool = True
    fallback_budget_seconds: float = 30.0
    fallback_max_rounds: int = 3
    candidate_limit: int = 50
    vector_min_similarity: float = 0.2
    retrieval_log_retention_days: int = 90


@dataclass(frozen=True)
class Settings:
    database_url: str
    internal_jwt_secret: str
    llm: ProviderSettings
    server: ServerSettings = field(default_factory=ServerSettings)
    storage: StorageSettings = field(default_factory=StorageSettings)
    retrieval: RetrievalSettings = field(default_factory=RetrievalSettings)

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
            llm=ProviderSettings.from_env(env),
            server=ServerSettings(
                host=env.get("HOST", "0.0.0.0"),
                port=int(env.get("PORT", "8003")),
                required_scope=env.get("MCP_KNOWLEDGE_SCOPE", "mcp:knowledge"),
            ),
            storage=StorageSettings(
                minio_endpoint=env.get("MINIO_ENDPOINT", "localhost:9000"),
                minio_access_key=env.get("MINIO_ACCESS_KEY", "minioadmin"),
                minio_secret_key=env.get("MINIO_SECRET_KEY", "minioadmin"),
                minio_bucket=env.get("MINIO_CORPUS_BUCKET", "corpus"),
                minio_secure=env.get("MINIO_SECURE", "false").lower() == "true",
            ),
            retrieval=RetrievalSettings(
                low_confidence_threshold=float(
                    env.get("KNOWLEDGE_LOW_CONFIDENCE_THRESHOLD", "0.35")
                ),
                fallback_enabled=env.get("KNOWLEDGE_FALLBACK_ENABLED", "true").lower() == "true",
                fallback_budget_seconds=float(env.get("KNOWLEDGE_FALLBACK_BUDGET_SECONDS", "30")),
                fallback_max_rounds=int(env.get("KNOWLEDGE_FALLBACK_MAX_ROUNDS", "3")),
                candidate_limit=int(env.get("KNOWLEDGE_CANDIDATE_LIMIT", "50")),
                vector_min_similarity=float(
                    env.get("KNOWLEDGE_VECTOR_MIN_SIMILARITY", "0.2")
                ),
                retrieval_log_retention_days=int(
                    env.get("RETRIEVAL_LOG_RETENTION_DAYS", "90")
                ),
            ),
        )

    def conninfo(self) -> str:
        return DatabaseUrl.conninfo(self.database_url)
