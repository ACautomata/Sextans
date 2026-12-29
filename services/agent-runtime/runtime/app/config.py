from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

from psycopg.conninfo import make_conninfo
from sextans.llm.provider import ProviderSettings

from runtime.app.compaction.model import CompactionConfig
from runtime.app.context import (
    DEFAULT_CHECKPOINT_SESSION_TOOL_RESULT_MAX_CHARS,
    DEFAULT_CHECKPOINT_TOOL_RESULT_MAX_CHARS,
    DEFAULT_CONTEXT_WINDOW_TOKENS,
    DEFAULT_MAX_TOKENS,
    ContextBudget,
    ContextBudgetConfigError,
    ToolResultRetention,
)
from runtime.app.mcp.client import (
    CALL_BUDGET_GRACE_SECONDS,
    McpCallBudgetConfigError,
    McpServerConfig,
)
from runtime.app.sandbox.model import DraftSandboxConfig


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
    mcp_numerics_url: str = "http://localhost:8014/mcp"
    mcp_numerics_scope: str = "mcp:numerics"
    mcp_numerics_timeout_seconds: float = 125.0
    mcp_numerics_call_budget_seconds: float = 130.0
    mcp_planning_url: str = "http://localhost:8015/mcp"
    mcp_planning_scope: str = "mcp:planning"
    mcp_planning_timeout_seconds: float = 10.0
    mcp_timeout_seconds: float = 10.0
    mcp_max_retries: int = 2
    mcp_retry_backoff_seconds: float = 0.2
    mcp_call_budget_seconds: float = 40.0
    handoff_consumer_enabled: bool = True
    handoff_consumer_group: str = "agent-runtime"
    handoff_claim_idle_ms: int = 60000
    max_concurrent_runs: int = 8
    event_stream_maxlen: int = 1000
    event_stream_ttl_seconds: int = 3600
    inflight_reconcile_interval_seconds: float = 30.0
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    context_max_tokens: int = DEFAULT_MAX_TOKENS
    tool_output_max_chars: int = 12000
    tool_result_checkpoint_max_chars: int = DEFAULT_CHECKPOINT_TOOL_RESULT_MAX_CHARS
    tool_result_session_max_chars: int = DEFAULT_CHECKPOINT_SESSION_TOOL_RESULT_MAX_CHARS
    handoff_draft_max_tokens: int | None = None
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_secure: bool = False
    raw_archive_bucket: str = "runtime-archive"
    archive_warning_bytes: int = 1024**3
    archive_fail_closed_bytes: int = 2 * 1024**3
    draft_sandbox_provider: str = "microsandbox"
    draft_sandbox_image: str = "sextans-numerics:0.1.0"
    draft_sandbox_image_digest: str = ""
    draft_sandbox_ttl_seconds: float = 24 * 60 * 60
    draft_sandbox_background_seconds: int = 120
    draft_sandbox_memory_bytes: int = 1024**3
    draft_sandbox_cpus: int = 2
    draft_sandbox_disk_quota_bytes: int = 512 * 1024**2
    draft_sandbox_reap_interval_seconds: float = 60.0
    draft_gvisor_runsc_path: str = "/opt/sextans-sandbox/bin/runsc"
    draft_gvisor_runsc_sha256: str = ""
    draft_gvisor_template_rootfs: str = "/opt/sextans-sandbox/rootfs"
    draft_gvisor_bundle_root: str = "/var/lib/sextans/draft-sandbox"
    draft_gvisor_cgroup_parent: str = "sextans-draft"
    compact_trigger_fraction: float = 0.70
    compact_tail_fraction: float = 0.20
    compact_sync_p95_target_ms: int = 500
    compact_failure_threshold: int = 3

    def __post_init__(self) -> None:
        CompactionConfig(
            trigger_fraction=self.compact_trigger_fraction,
            tail_fraction=self.compact_tail_fraction,
            sync_p95_target_ms=self.compact_sync_p95_target_ms,
            failure_threshold=self.compact_failure_threshold,
        )
        ContextBudget.check_limits(
            window_tokens=self.context_window_tokens,
            max_tokens=self.context_max_tokens,
            output_reserve_tokens=self.llm.max_output_tokens,
        )
        if self.tool_output_max_chars <= 0:
            raise ContextBudgetConfigError(
                "TOOL_OUTPUT_MAX_CHARS must be a positive integer, got "
                f"{self.tool_output_max_chars!r}"
            )
        ToolResultRetention(
            max_result_chars=self.tool_result_checkpoint_max_chars,
            max_session_chars=self.tool_result_session_max_chars,
        )
        ContextBudget.check_limits(
            window_tokens=self.context_window_tokens,
            max_tokens=self.resolved_handoff_draft_max_tokens,
            output_reserve_tokens=self.llm.max_output_tokens,
            input_name="HANDOFF_DRAFT_MAX_TOKENS",
        )
        self._validate_mcp_call_budget()
        self._validate_sandbox()

    def _validate_sandbox(self) -> None:
        if self.draft_sandbox_provider not in {"microsandbox", "gvisor"}:
            raise ValueError("DRAFT_SANDBOX_PROVIDER 只能是 microsandbox 或 gvisor")
        if (
            not isinstance(self.draft_sandbox_ttl_seconds, (int, float))
            or not math.isfinite(self.draft_sandbox_ttl_seconds)
            or self.draft_sandbox_ttl_seconds <= 0
        ):
            raise ValueError("DRAFT_SANDBOX_TTL_SECONDS 必须为正数")
        if (
            isinstance(self.draft_sandbox_background_seconds, bool)
            or not isinstance(self.draft_sandbox_background_seconds, int)
            or not 1 <= self.draft_sandbox_background_seconds <= 120
        ):
            raise ValueError("DRAFT_SANDBOX_BACKGROUND_SECONDS 必须在 1 到 120 秒之间")
        for label, value in (
            ("内存上限", self.draft_sandbox_memory_bytes),
            ("CPU 上限", self.draft_sandbox_cpus),
            ("磁盘配额", self.draft_sandbox_disk_quota_bytes),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"草稿沙箱{label}必须为正整数")
        if (
            not math.isfinite(self.draft_sandbox_reap_interval_seconds)
            or self.draft_sandbox_reap_interval_seconds <= 0
        ):
            raise ValueError("草稿沙箱回收间隔必须为正数")
        if self.draft_sandbox_provider == "gvisor":
            digest = self.draft_gvisor_runsc_sha256.lower()
            if len(digest) != 64 or any(
                ch not in "0123456789abcdef" for ch in digest
            ):
                raise ValueError("gVisor 后端必须配置有效的 runsc SHA-256 校验值")

    def draft_sandbox_config(self) -> DraftSandboxConfig:
        return DraftSandboxConfig(
            ttl_seconds=self.draft_sandbox_ttl_seconds,
            background_hard_seconds=self.draft_sandbox_background_seconds,
            memory_bytes=self.draft_sandbox_memory_bytes,
            cpus=self.draft_sandbox_cpus,
            disk_quota_bytes=self.draft_sandbox_disk_quota_bytes,
        )

    def mcp_server_configs(self) -> tuple[McpServerConfig, ...]:
        """Per-server MCP client settings; each config owns its own limit checks."""
        shared = {
            "max_retries": self.mcp_max_retries,
            "retry_backoff_seconds": self.mcp_retry_backoff_seconds,
            "call_budget_seconds": self.mcp_call_budget_seconds,
        }
        return (
            McpServerConfig(
                name="compound",
                url=self.mcp_compound_url,
                scope=self.mcp_compound_scope,
                timeout_seconds=self.mcp_timeout_seconds,
                **shared,
            ),
            McpServerConfig(
                name="properties",
                url=self.mcp_properties_url,
                scope=self.mcp_properties_scope,
                timeout_seconds=self.mcp_properties_timeout_seconds,
                **shared,
            ),
            McpServerConfig(
                name="knowledge",
                url=self.mcp_knowledge_url,
                scope=self.mcp_knowledge_scope,
                timeout_seconds=self.mcp_knowledge_timeout_seconds,
                **shared,
            ),
            McpServerConfig(
                name="formulation",
                url=self.mcp_formulation_url,
                scope=self.mcp_formulation_scope,
                timeout_seconds=self.mcp_timeout_seconds,
                **shared,
            ),
            McpServerConfig(
                name="collaboration",
                url=self.mcp_collaboration_url,
                scope=self.mcp_collaboration_scope,
                timeout_seconds=self.mcp_timeout_seconds,
                **shared,
            ),
            McpServerConfig(
                name="templates",
                url=self.mcp_templates_url,
                scope=self.mcp_templates_scope,
                timeout_seconds=self.mcp_timeout_seconds,
                **shared,
            ),
            McpServerConfig(
                name="memory",
                url=self.mcp_memory_url,
                scope=self.mcp_memory_scope,
                timeout_seconds=self.mcp_timeout_seconds,
                **shared,
            ),
            McpServerConfig(
                name="numerics",
                url=self.mcp_numerics_url,
                scope=self.mcp_numerics_scope,
                timeout_seconds=self.mcp_numerics_timeout_seconds,
                call_budget_seconds=self.mcp_numerics_call_budget_seconds,
                max_retries=self.mcp_max_retries,
                retry_backoff_seconds=self.mcp_retry_backoff_seconds,
            ),
            McpServerConfig(
                name="planning",
                url=self.mcp_planning_url,
                scope=self.mcp_planning_scope,
                timeout_seconds=self.mcp_planning_timeout_seconds,
                **shared,
            ),
        )

    def _validate_mcp_call_budget(self) -> None:
        # Each McpServerConfig validates its own timeout, retry, backoff and
        # timeout<=budget constraints; Settings only checks the cross-item run bound.
        self.mcp_server_configs()
        if (
            not math.isfinite(self.run_timeout_seconds)
            or self.run_timeout_seconds <= 0
            or self.mcp_call_budget_seconds >= self.run_timeout_seconds
        ):
            raise McpCallBudgetConfigError(
                "MCP_CALL_BUDGET_SECONDS must be less than RUN_TIMEOUT_SECONDS "
                f"({self.mcp_call_budget_seconds} >= {self.run_timeout_seconds})"
            )
        numerics_outer = (
            self.mcp_numerics_call_budget_seconds + CALL_BUDGET_GRACE_SECONDS
        )
        if not math.isfinite(numerics_outer) or numerics_outer >= self.run_timeout_seconds:
            raise McpCallBudgetConfigError(
                "MCP_NUMERICS_CALL_BUDGET_SECONDS plus outer grace must be less than "
                f"RUN_TIMEOUT_SECONDS ({numerics_outer} >= {self.run_timeout_seconds})"
            )

    @property
    def resolved_handoff_draft_max_tokens(self) -> int:
        if self.handoff_draft_max_tokens is not None:
            return self.handoff_draft_max_tokens
        return self.context_window_tokens - self.llm.max_output_tokens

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
        llm = ProviderSettings.from_env(env)
        context_window_tokens = cls._int_env(
            env, "CONTEXT_WINDOW_TOKENS", DEFAULT_CONTEXT_WINDOW_TOKENS
        )
        raw_context_max_tokens = env.get("CONTEXT_MAX_TOKENS")
        if raw_context_max_tokens is None or raw_context_max_tokens.strip() == "":
            derived_budget = context_window_tokens - llm.max_output_tokens
            if derived_budget <= 0:
                raise ContextBudgetConfigError(
                    "CONTEXT_WINDOW_TOKENS must be greater than LLM_MAX_OUTPUT_TOKENS "
                    f"({context_window_tokens} <= {llm.max_output_tokens})"
                )
            context_max_tokens = derived_budget
        else:
            context_max_tokens = cls._int_env(env, "CONTEXT_MAX_TOKENS", 0)
        raw_handoff_draft = env.get("HANDOFF_DRAFT_MAX_TOKENS")
        handoff_draft_max_tokens = (
            None
            if raw_handoff_draft is None or raw_handoff_draft.strip() == ""
            else cls._int_env(env, "HANDOFF_DRAFT_MAX_TOKENS", 0)
        )
        return cls(
            database_url=env.get(
                "DATABASE_URL",
                "postgresql://agent_runtime:agent_runtime@localhost:5432/sextans",
            ),
            redis_url=env.get("REDIS_URL", "redis://localhost:6379/0"),
            internal_jwt_secret=secret,
            llm=llm,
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
            mcp_numerics_url=env.get("MCP_NUMERICS_URL", "http://localhost:8014/mcp"),
            mcp_numerics_scope=env.get("MCP_NUMERICS_SCOPE", "mcp:numerics"),
            mcp_numerics_timeout_seconds=float(env.get("MCP_NUMERICS_TIMEOUT_SECONDS", "125")),
            mcp_numerics_call_budget_seconds=float(
                env.get("MCP_NUMERICS_CALL_BUDGET_SECONDS", "130")
            ),
            mcp_planning_url=env.get("MCP_PLANNING_URL", "http://localhost:8015/mcp"),
            mcp_planning_scope=env.get("MCP_PLANNING_SCOPE", "mcp:planning"),
            mcp_planning_timeout_seconds=float(env.get("MCP_PLANNING_TIMEOUT_SECONDS", "10")),
            mcp_timeout_seconds=float(env.get("MCP_TIMEOUT_SECONDS", "10")),
            mcp_max_retries=int(env.get("MCP_MAX_RETRIES", "2")),
            mcp_retry_backoff_seconds=float(env.get("MCP_RETRY_BACKOFF_SECONDS", "0.2")),
            mcp_call_budget_seconds=float(env.get("MCP_CALL_BUDGET_SECONDS", "40")),
            handoff_consumer_enabled=env.get("HANDOFF_CONSUMER_ENABLED", "true").lower() == "true",
            handoff_consumer_group=env.get("HANDOFF_CONSUMER_GROUP", "agent-runtime"),
            handoff_claim_idle_ms=int(env.get("HANDOFF_CLAIM_IDLE_MS", "60000")),
            max_concurrent_runs=int(env.get("MAX_CONCURRENT_RUNS", "8")),
            event_stream_maxlen=int(env.get("EVENT_STREAM_MAXLEN", "1000")),
            event_stream_ttl_seconds=int(env.get("EVENT_STREAM_TTL_SECONDS", "3600")),
            inflight_reconcile_interval_seconds=float(
                env.get("INFLIGHT_RECONCILE_INTERVAL_SECONDS", "30")
            ),
            context_window_tokens=context_window_tokens,
            context_max_tokens=context_max_tokens,
            tool_output_max_chars=cls._int_env(env, "TOOL_OUTPUT_MAX_CHARS", 12000),
            tool_result_checkpoint_max_chars=cls._int_env(
                env,
                "TOOL_RESULT_CHECKPOINT_MAX_CHARS",
                DEFAULT_CHECKPOINT_TOOL_RESULT_MAX_CHARS,
            ),
            tool_result_session_max_chars=cls._int_env(
                env,
                "TOOL_RESULT_SESSION_MAX_CHARS",
                DEFAULT_CHECKPOINT_SESSION_TOOL_RESULT_MAX_CHARS,
            ),
            handoff_draft_max_tokens=handoff_draft_max_tokens,
            minio_endpoint=env.get("MINIO_ENDPOINT", "localhost:9000"),
            minio_access_key=env.get("MINIO_ACCESS_KEY", "minioadmin"),
            minio_secret_key=env.get("MINIO_SECRET_KEY", "minioadmin"),
            minio_secure=env.get("MINIO_SECURE", "false").lower() == "true",
            raw_archive_bucket=env.get("MINIO_RAW_ARCHIVE_BUCKET", "runtime-archive"),
            archive_warning_bytes=int(env.get("ARCHIVE_WARNING_BYTES", str(1024**3))),
            archive_fail_closed_bytes=int(env.get("ARCHIVE_FAIL_CLOSED_BYTES", str(2 * 1024**3))),
            draft_sandbox_provider=env.get("DRAFT_SANDBOX_PROVIDER", "microsandbox"),
            draft_sandbox_image=env.get(
                "DRAFT_SANDBOX_IMAGE",
                f"sextans-numerics:{env.get('SEXTANS_VERSION', '0.1.0')}",
            ),
            draft_sandbox_image_digest=env.get("DRAFT_SANDBOX_IMAGE_DIGEST", ""),
            draft_sandbox_ttl_seconds=float(
                env.get("DRAFT_SANDBOX_TTL_SECONDS", str(24 * 60 * 60))
            ),
            draft_sandbox_background_seconds=cls._int_env(
                env, "DRAFT_SANDBOX_BACKGROUND_SECONDS", 120
            ),
            draft_sandbox_memory_bytes=cls._int_env(
                env, "DRAFT_SANDBOX_MEMORY_BYTES", 1024**3
            ),
            draft_sandbox_cpus=cls._int_env(env, "DRAFT_SANDBOX_CPUS", 2),
            draft_sandbox_disk_quota_bytes=cls._int_env(
                env, "DRAFT_SANDBOX_DISK_QUOTA_BYTES", 512 * 1024**2
            ),
            draft_sandbox_reap_interval_seconds=float(
                env.get("DRAFT_SANDBOX_REAP_INTERVAL_SECONDS", "60")
            ),
            draft_gvisor_runsc_path=env.get(
                "DRAFT_GVISOR_RUNSC_PATH", "/opt/sextans-sandbox/bin/runsc"
            ),
            draft_gvisor_runsc_sha256=env.get("DRAFT_GVISOR_RUNSC_SHA256", ""),
            draft_gvisor_template_rootfs=env.get(
                "DRAFT_GVISOR_TEMPLATE_ROOTFS", "/opt/sextans-sandbox/rootfs"
            ),
            draft_gvisor_bundle_root=env.get(
                "DRAFT_GVISOR_BUNDLE_ROOT", "/var/lib/sextans/draft-sandbox"
            ),
            draft_gvisor_cgroup_parent=env.get(
                "DRAFT_GVISOR_CGROUP_PARENT", "sextans-draft"
            ),
            compact_trigger_fraction=cls._float_env(env, "COMPACT_TRIGGER_FRACTION", 0.70),
            compact_tail_fraction=cls._float_env(env, "COMPACT_TAIL_FRACTION", 0.20),
            compact_sync_p95_target_ms=cls._int_env(env, "COMPACT_SYNC_P95_TARGET_MS", 500),
            compact_failure_threshold=cls._int_env(env, "COMPACT_FAILURE_THRESHOLD", 3),
        )

    @staticmethod
    def _float_env(env: Mapping[str, str], key: str, default: float) -> float:
        raw = env.get(key)
        if raw is None or raw.strip() == "":
            return default
        try:
            return float(raw)
        except ValueError as exc:
            raise ContextBudgetConfigError(f"{key}={raw!r} must be a number") from exc

    @staticmethod
    def _int_env(env: Mapping[str, str], key: str, default: int) -> int:
        raw = env.get(key)
        if raw is None or raw.strip() == "":
            return default
        try:
            return int(raw)
        except ValueError as exc:
            raise ContextBudgetConfigError(f"{key}={raw!r} must be an integer") from exc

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
