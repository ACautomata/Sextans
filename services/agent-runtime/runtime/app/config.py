from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

from psycopg.conninfo import make_conninfo
from sextans.llm.provider import ProviderSettings


@dataclass(frozen=True)
class Settings:
    database_url: str
    redis_url: str
    internal_jwt_secret: str
    llm: ProviderSettings
    fake_llm_delay_seconds: float = 0.02
    review_classifier_enabled: bool = True
    presentation_classifier_enabled: bool = True
    presentation_classifier_timeout_seconds: float = 15.0
    review_call_rate_limit: int = 30
    review_call_rate_window_seconds: int = 60
    fake_llm_script: str = ""
    control_plane_url: str = "http://localhost:8000"
    async_demo_delay_seconds: float = 0.05
    run_timeout_seconds: float = 300.0
    mcp_compound_url: str = "http://localhost:8002/mcp"
    mcp_compound_scope: str = "mcp:compound"
    mcp_properties_url: str = "http://localhost:8003/mcp"
    mcp_properties_scope: str = "mcp:properties"
    mcp_properties_timeout_seconds: float = 30.0
    skills_dir: str = ""
    mcp_knowledge_url: str = "http://localhost:8004/mcp"
    mcp_knowledge_scope: str = "mcp:knowledge"
    mcp_knowledge_timeout_seconds: float = 35.0
    mcp_formulation_url: str = "http://localhost:8005/mcp"
    mcp_formulation_scope: str = "mcp:formulation"
    mcp_templates_url: str = "http://localhost:8006/mcp"
    mcp_templates_scope: str = "mcp:templates"
    mcp_memory_url: str = "http://localhost:8007/mcp"
    mcp_memory_scope: str = "mcp:memory"
    mcp_collaboration_url: str = "http://localhost:8008/mcp"
    mcp_collaboration_scope: str = "mcp:collaboration"
    mcp_timeout_seconds: float = 10.0
    mcp_max_retries: int = 2
    mcp_retry_backoff_seconds: float = 0.2
    handoff_consumer_enabled: bool = True
    handoff_consumer_group: str = "agent-runtime"
    handoff_claim_idle_ms: int = 60000
    max_concurrent_runs: int = 8
    event_stream_maxlen: int = 1000
    event_stream_ttl_seconds: int = 3600
    inflight_reconcile_interval_seconds: float = 30.0
    context_max_tokens: int = 32000
    tool_output_max_chars: int = 12000
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_secure: bool = False
    raw_archive_bucket: str = "runtime-archive"
    archive_warning_bytes: int = 1024**3
    archive_fail_closed_bytes: int = 2 * 1024**3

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
            presentation_classifier_enabled=env.get(
                "PRESENTATION_CLASSIFIER_ENABLED", "true"
            ).lower()
            == "true",
            presentation_classifier_timeout_seconds=float(
                env.get("PRESENTATION_CLASSIFIER_TIMEOUT_SECONDS", "15")
            ),
            review_call_rate_limit=int(env.get("REVIEW_CALL_RATE_LIMIT", "30")),
            review_call_rate_window_seconds=int(env.get("REVIEW_CALL_RATE_WINDOW_SECONDS", "60")),
            fake_llm_script=env.get("FAKE_LLM_SCRIPT", ""),
            control_plane_url=env.get("CONTROL_PLANE_URL", "http://localhost:8000"),
            async_demo_delay_seconds=float(env.get("ASYNC_DEMO_DELAY_SECONDS", "0.05")),
            run_timeout_seconds=float(env.get("RUN_TIMEOUT_SECONDS", "300")),
            mcp_compound_url=env.get("MCP_COMPOUND_URL", "http://localhost:8002/mcp"),
            mcp_compound_scope=env.get("MCP_COMPOUND_SCOPE", "mcp:compound"),
            mcp_properties_url=env.get("MCP_PROPERTIES_URL", "http://localhost:8003/mcp"),
            mcp_properties_scope=env.get("MCP_PROPERTIES_SCOPE", "mcp:properties"),
            mcp_properties_timeout_seconds=float(env.get("MCP_PROPERTIES_TIMEOUT_SECONDS", "30")),
            skills_dir=env.get("SKILLS_DIR", ""),
            mcp_knowledge_url=env.get("MCP_KNOWLEDGE_URL", "http://localhost:8004/mcp"),
            mcp_knowledge_scope=env.get("MCP_KNOWLEDGE_SCOPE", "mcp:knowledge"),
            mcp_knowledge_timeout_seconds=float(env.get("MCP_KNOWLEDGE_TIMEOUT_SECONDS", "35")),
            mcp_formulation_url=env.get("MCP_FORMULATION_URL", "http://localhost:8005/mcp"),
            mcp_formulation_scope=env.get("MCP_FORMULATION_SCOPE", "mcp:formulation"),
            mcp_templates_url=env.get("MCP_TEMPLATES_URL", "http://localhost:8006/mcp"),
            mcp_templates_scope=env.get("MCP_TEMPLATES_SCOPE", "mcp:templates"),
            mcp_memory_url=env.get("MCP_MEMORY_URL", "http://localhost:8007/mcp"),
            mcp_memory_scope=env.get("MCP_MEMORY_SCOPE", "mcp:memory"),
            mcp_collaboration_url=env.get("MCP_COLLABORATION_URL", "http://localhost:8008/mcp"),
            mcp_collaboration_scope=env.get("MCP_COLLABORATION_SCOPE", "mcp:collaboration"),
            mcp_timeout_seconds=float(env.get("MCP_TIMEOUT_SECONDS", "10")),
            mcp_max_retries=int(env.get("MCP_MAX_RETRIES", "2")),
            mcp_retry_backoff_seconds=float(env.get("MCP_RETRY_BACKOFF_SECONDS", "0.2")),
            handoff_consumer_enabled=env.get("HANDOFF_CONSUMER_ENABLED", "true").lower() == "true",
            handoff_consumer_group=env.get("HANDOFF_CONSUMER_GROUP", "agent-runtime"),
            handoff_claim_idle_ms=int(env.get("HANDOFF_CLAIM_IDLE_MS", "60000")),
            max_concurrent_runs=int(env.get("MAX_CONCURRENT_RUNS", "8")),
            event_stream_maxlen=int(env.get("EVENT_STREAM_MAXLEN", "1000")),
            event_stream_ttl_seconds=int(env.get("EVENT_STREAM_TTL_SECONDS", "3600")),
            inflight_reconcile_interval_seconds=float(
                env.get("INFLIGHT_RECONCILE_INTERVAL_SECONDS", "30")
            ),
            context_max_tokens=int(env.get("CONTEXT_MAX_TOKENS", "32000")),
            tool_output_max_chars=int(env.get("TOOL_OUTPUT_MAX_CHARS", "12000")),
            minio_endpoint=env.get("MINIO_ENDPOINT", "localhost:9000"),
            minio_access_key=env.get("MINIO_ACCESS_KEY", "minioadmin"),
            minio_secret_key=env.get("MINIO_SECRET_KEY", "minioadmin"),
            minio_secure=env.get("MINIO_SECURE", "false").lower() == "true",
            raw_archive_bucket=env.get("MINIO_RAW_ARCHIVE_BUCKET", "runtime-archive"),
            archive_warning_bytes=int(env.get("ARCHIVE_WARNING_BYTES", str(1024**3))),
            archive_fail_closed_bytes=int(env.get("ARCHIVE_FAIL_CLOSED_BYTES", str(2 * 1024**3))),
        )

    def conninfo(self, schema: str) -> str:
        parsed = urlparse(self.database_url)
        return make_conninfo(
            host=parsed.hostname or "localhost",
            port=parsed.port or 5432,
            dbname=unquote(parsed.path.lstrip("/")),
            user=unquote(parsed.username or ""),
            password=unquote(parsed.password or ""),
            options=f"-c search_path={schema}",
        )
