from __future__ import annotations

import ipaddress
import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from application.compaction.model import (
    DEFAULT_CONTEXT_WINDOW_TOKENS,
    DEFAULT_OUTPUT_RESERVE_TOKENS,
    ContextBudget,
    InvalidContextBudget,
)
from application.session.model import (
    DEFAULT_MAX_MESSAGE_CONTENT_LENGTH,
    DEFAULT_MAX_SESSION_TITLE_LENGTH,
    DEFAULT_RUN_LEASE_SECONDS,
)

BASE_DIR = Path(__file__).resolve().parent.parent

DEBUG = os.environ.get("DJANGO_DEBUG", "false").lower() == "true"
_SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY")
if not _SECRET_KEY:
    if not DEBUG:
        raise RuntimeError("DJANGO_SECRET_KEY must be set when DJANGO_DEBUG is false")
    _SECRET_KEY = "dev-insecure-secret-key"
if not DEBUG and _SECRET_KEY == "dev-insecure-secret-key":
    raise RuntimeError("DJANGO_SECRET_KEY must not use the dev default when DJANGO_DEBUG is false")
SECRET_KEY = _SECRET_KEY
ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "*").split(",")

INSTALLED_APPS = [
    "django.contrib.sessions",
    "rest_framework",
    "drf_spectacular",
    "adapter.db.identity",
    "adapter.db.session",
]

# 8 layers, outer to inner:
# RequestID -> Tenant -> Authentication -> Authorization -> Audit -> RateLimit
# -> Django built-ins (Security / Common / CSRF / response buffering) -> ExceptionLogging.
# SessionMiddleware sits between Tenant and Authentication because the domain
# authentication layer reads the Django session cookie.
# MetricsMiddleware (after RequestID) and ResponseBufferingMiddleware (with the
# built-ins) are additive observability layers: they record HTTP metrics and force
# non-streaming responses to render without changing the spec's security order.
MIDDLEWARE = [
    "adapter.web.middleware.RequestIDMiddleware",
    "adapter.web.metrics.MetricsMiddleware",
    "adapter.web.middleware.TenantMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "adapter.web.middleware.SessionAuthMiddleware",
    "adapter.web.middleware.AdminSessionAuthMiddleware",
    "adapter.web.middleware.AuthorizationMiddleware",
    "adapter.web.middleware.AuditMiddleware",
    "adapter.web.middleware.RateLimitMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "adapter.web.middleware.ResponseBufferingMiddleware",
    "adapter.web.middleware.ExceptionLoggingMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": []},
    }
]

_DB_NAME = os.environ.get("POSTGRES_DB", "sextans")
_DB_USER = os.environ.get("POSTGRES_USER", "control_plane")
_DB_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "control_plane")
_DB_HOST = os.environ.get("POSTGRES_HOST", "localhost")
_DB_PORT = os.environ.get("POSTGRES_PORT", "5432")
_DB_CONN_MAX_AGE = int(os.environ.get("DB_CONN_MAX_AGE", "60"))
_TEST_DB_NAME = os.environ.get("POSTGRES_TEST_DB", f"test_sextans_cp_{os.getpid()}")


class DatabaseSettingsBuilder:
    def postgres(self, schema: str, *, mirror: str | None = None) -> dict:
        test = {"MIRROR": mirror} if mirror else {"NAME": _TEST_DB_NAME}
        return {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": _DB_NAME,
            "USER": _DB_USER,
            "PASSWORD": _DB_PASSWORD,
            "HOST": _DB_HOST,
            "PORT": _DB_PORT,
            "OPTIONS": {"options": f"-c search_path={schema},public"},
            "CONN_MAX_AGE": _DB_CONN_MAX_AGE,
            "TEST": test,
        }


DatabaseConfig = DatabaseSettingsBuilder()


class ProxySslHeaderPolicy:
    """Parses the SECURE_PROXY_SSL_HEADER env ("Header-Name:value") into Django's setting."""

    ENV_VAR = "SECURE_PROXY_SSL_HEADER"

    def from_env(self, environ: Mapping[str, str]) -> tuple[str, str] | None:
        raw = environ.get(self.ENV_VAR, "").strip()
        if not raw:
            return None
        header, separator, expected = raw.partition(":")
        name = header.strip().upper().replace("-", "_")
        if not separator or not name or not expected.strip():
            raise RuntimeError("SECURE_PROXY_SSL_HEADER must be in the form 'Header-Name:value'")
        if not name.startswith("HTTP_"):
            name = f"HTTP_{name}"
        return (name, expected.strip())


ProxySSLConfig = ProxySslHeaderPolicy()


DATABASES = {
    "default": DatabaseConfig.postgres("identity"),
    # Both aliases point at the same database in production; tests mirror the
    # default test database and migrate the session schema onto it explicitly.
    "session": DatabaseConfig.postgres("session", mirror="default"),
}

DATABASE_ROUTERS = ["adapter.db.router.ControlPlaneRouter"]

# New hashes use Argon2id (Django default parameters exceed the OWASP minimum);
# existing PBKDF2-SHA256 hashes remain verifiable so no forced reset is required.
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.BCryptSHA256PasswordHasher",
    "django.contrib.auth.hashers.ScryptPasswordHasher",
]
AUTH_PASSWORD_VALIDATORS = []
LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "false").lower() == "true"
# Trust X-Forwarded-Proto from the reverse proxy only when explicitly configured,
# e.g. SECURE_PROXY_SSL_HEADER=X-Forwarded-Proto:https.
SECURE_PROXY_SSL_HEADER = ProxySSLConfig.from_env(os.environ)


class TrustedProxyConfig:
    """Normalizes trusted proxy CIDRs once and resolves client IPs from proxy headers."""

    ENV_VAR = "TRUSTED_PROXY_CIDRS"

    def __init__(self, cidrs: Sequence[str] = ()) -> None:
        networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for entry in cidrs:
            cidr = str(entry).strip()
            if not cidr:
                continue
            try:
                networks.append(ipaddress.ip_network(cidr, strict=False))
            except ValueError as error:
                raise RuntimeError(f"{self.ENV_VAR} contains an invalid network: {cidr}") from error
        self._networks = tuple(networks)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> TrustedProxyConfig:
        raw = environ.get(cls.ENV_VAR, "").strip()
        if not raw:
            return cls()
        return cls(raw.split(","))

    @property
    def cidrs(self) -> tuple[str, ...]:
        return tuple(str(network) for network in self._networks)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, TrustedProxyConfig):
            return NotImplemented
        return self._networks == other._networks

    def __repr__(self) -> str:
        return f"TrustedProxyConfig({self.cidrs!r})"

    def is_trusted_proxy(self, ip: str) -> bool:
        address = self._parse_ip(ip)
        if address is None:
            return False
        return any(
            network.version == address.version and address in network for network in self._networks
        )

    def resolve_client_ip(
        self,
        remote_addr: str | None,
        forwarded_for: str | None = None,
        real_ip: str | None = None,
    ) -> str | None:
        """Resolve the client IP, trusting XFF/X-Real-IP only from configured proxies.

        Hops are validated right to left: the immediate peer (``remote_addr``) must be a
        trusted proxy, and each ``X-Forwarded-For`` entry is only skipped while it is
        itself a trusted proxy. The first untrusted hop is the client; forged entries
        further left are never adopted. An unparseable hop stops the walk fail-closed at
        the last trusted proxy. IPv4-mapped IPv6 addresses are folded to IPv4 before any
        trust or output decision so rate-limit keys and audit IPs are stable.
        """
        remote = self.normalize_ip(remote_addr)
        if remote is None or not self.is_trusted_proxy(remote):
            return remote
        hops = [hop.strip() for hop in (forwarded_for or "").split(",") if hop.strip()]
        if hops:
            return self._resolve_forwarded_chain(remote, hops)
        resolved_real_ip = self.normalize_ip(real_ip)
        if resolved_real_ip is not None:
            return resolved_real_ip
        return remote

    def _resolve_forwarded_chain(self, remote: str, hops: Sequence[str]) -> str:
        current = remote
        for raw_hop in reversed(hops):
            hop = self.normalize_ip(raw_hop)
            if hop is None:
                return current
            if not self.is_trusted_proxy(hop):
                return hop
            current = hop
        return current

    @classmethod
    def normalize_ip(cls, raw: str | None) -> str | None:
        address = cls._parse_ip(raw)
        return None if address is None else str(address)

    @staticmethod
    def _parse_ip(
        raw: str | None,
    ) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
        if not raw:
            return None
        try:
            address = ipaddress.ip_address(raw.strip())
        except ValueError:
            return None
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            return address.ipv4_mapped
        return address


# Only these peers may supply X-Forwarded-For / X-Real-IP as the client address.
# Empty by default: every request uses REMOTE_ADDR unless explicitly behind a proxy.
TRUSTED_PROXY_CONFIG = TrustedProxyConfig.from_env(os.environ)
TRUSTED_PROXY_CIDRS = TRUSTED_PROXY_CONFIG.cidrs
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_TRUSTED_ORIGINS = [o for o in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if o]

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["adapter.web.auth.DomainSessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "UNAUTHENTICATED_USER": None,
    "EXCEPTION_HANDLER": "adapter.web.errors.api_exception_handler",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

SPECTACULAR_SETTINGS = {"TITLE": "Sextans Control Plane API", "VERSION": "0.1.0"}

AGENT_RUNTIME_URL = os.environ.get("AGENT_RUNTIME_URL", "http://localhost:8001")
# Knowledge service internal HTTP API (admin portal document ingestion). The control
# plane talks to it with an internal JWT (scope KNOWLEDGE_INGEST_SCOPE) and never
# connects to the knowledge database.
KNOWLEDGE_INTERNAL_URL = os.environ.get("KNOWLEDGE_INTERNAL_URL", "http://localhost:8004")
KNOWLEDGE_INGEST_SCOPE = os.environ.get("KNOWLEDGE_INGEST_SCOPE", "knowledge:ingest")
ADMIN_DOCUMENT_MAX_BYTES = int(
    os.environ.get("ADMIN_DOCUMENT_MAX_BYTES", str(100 * 1024 * 1024))
)
# 管理端压缩包批量录入的安全边界（ADR 0024）：整包大小、解压总量、文件数、
# 单文件大小与压缩比上限；超限即整次上传被拒。
ADMIN_ARCHIVE_MAX_BYTES = int(
    os.environ.get("ADMIN_ARCHIVE_MAX_BYTES", str(200 * 1024 * 1024))
)
ADMIN_ARCHIVE_MAX_EXTRACTED_BYTES = int(
    os.environ.get("ADMIN_ARCHIVE_MAX_EXTRACTED_BYTES", str(1024 * 1024 * 1024))
)
ADMIN_ARCHIVE_MAX_FILES = int(os.environ.get("ADMIN_ARCHIVE_MAX_FILES", "500"))
ADMIN_ARCHIVE_MAX_FILE_BYTES = int(
    os.environ.get("ADMIN_ARCHIVE_MAX_FILE_BYTES", str(100 * 1024 * 1024))
)
ADMIN_ARCHIVE_MAX_COMPRESSION_RATIO = int(
    os.environ.get("ADMIN_ARCHIVE_MAX_COMPRESSION_RATIO", "100")
)
_INTERNAL_JWT_SECRET = os.environ.get("INTERNAL_JWT_SECRET")
if not _INTERNAL_JWT_SECRET:
    if not DEBUG:
        raise RuntimeError("INTERNAL_JWT_SECRET must be set when DJANGO_DEBUG is false")
    _INTERNAL_JWT_SECRET = "dev-internal-jwt-secret"
if not DEBUG and _INTERNAL_JWT_SECRET == "dev-internal-jwt-secret":
    raise RuntimeError(
        "INTERNAL_JWT_SECRET must not use the dev default when DJANGO_DEBUG is false"
    )
INTERNAL_JWT_SECRET = _INTERNAL_JWT_SECRET
MCP_PROPERTIES_URL = os.environ.get("MCP_PROPERTIES_URL", "http://localhost:8003/mcp")
MCP_PROPERTIES_SCOPE = os.environ.get("MCP_PROPERTIES_SCOPE", "mcp:properties")
MCP_FORMULATION_URL = os.environ.get("MCP_FORMULATION_URL", "http://localhost:8005/mcp")
MCP_FORMULATION_SCOPE = os.environ.get("MCP_FORMULATION_SCOPE", "mcp:formulation")
MCP_PLANNING_URL = os.environ.get("MCP_PLANNING_URL", "http://planning:8015/mcp")
MCP_PLANNING_SCOPE = os.environ.get("MCP_PLANNING_SCOPE", "mcp:planning")
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
# Celery (Redis broker) runs background tasks: audit retention purge, task-event
# outbox flushing and research-task event dispatch. Workers are started with
# `celery -A config worker`.
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", REDIS_URL)
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", REDIS_URL)
CELERY_TASK_ALWAYS_EAGER = os.environ.get("CELERY_TASK_ALWAYS_EAGER", "false").lower() == "true"
CELERY_TIMEZONE = "UTC"
CELERY_BEAT_SCHEDULE = {
    "purge-audit-logs-daily": {
        "task": "adapter.tasks.purge_audit_logs",
        "schedule": 86400.0,
    },
    "relay-task-events-periodic": {
        "task": "adapter.tasks.relay_task_events_once",
        "schedule": 1.0,
    },
    "dispatch-research-task-events-periodic": {
        "task": "adapter.tasks.dispatch_research_task_events_once",
        "schedule": 1.0,
    },
}
EVENT_CONSUMER_GROUP = os.environ.get("EVENT_CONSUMER_GROUP", "control-plane")
EVENT_CLAIM_IDLE_MS = int(os.environ.get("EVENT_CLAIM_IDLE_MS", "60000"))
EVENT_MAX_DELIVERIES = int(os.environ.get("EVENT_MAX_DELIVERIES", "5"))
EVENT_DEAD_LETTER_STREAM = os.environ.get("EVENT_DEAD_LETTER_STREAM", "events:dead-letter")

# MinIO object storage for exported artifact files (Word/PDF experiment plans).
MINIO_ENDPOINT = os.environ.get("MINIO_ENDPOINT", "localhost:9000")
MINIO_ACCESS_KEY = os.environ.get("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.environ.get("MINIO_SECRET_KEY", "minioadmin")
MINIO_ARTIFACTS_BUCKET = os.environ.get("MINIO_ARTIFACTS_BUCKET", "artifacts")
MINIO_RAW_ARCHIVE_BUCKET = os.environ.get("MINIO_RAW_ARCHIVE_BUCKET", "runtime-archive")
MINIO_SECURE = os.environ.get("MINIO_SECURE", "false").lower() == "true"


class RateLimitThresholdParser:
    """Parses a "<limit>,<window_seconds>" env var into a rate-limit threshold pair."""

    def from_env(
        self, environ: Mapping[str, str], name: str, default: tuple[int, int]
    ) -> tuple[int, int]:
        raw = environ.get(name, "").strip()
        if not raw:
            return default
        parts = [part.strip() for part in raw.split(",")]
        if len(parts) != 2:
            raise RuntimeError(f"{name} must be in the form 'limit,window_seconds' (e.g. 60,60)")
        try:
            limit = int(parts[0])
            window_seconds = int(parts[1])
        except ValueError as error:
            raise RuntimeError(
                f"{name} must be in the form 'limit,window_seconds' (e.g. 60,60)"
            ) from error
        if limit < 1 or window_seconds < 1:
            raise RuntimeError(f"{name} limit and window_seconds must be positive integers")
        return (limit, window_seconds)


RateLimitConfig = RateLimitThresholdParser()


# Rate limits: (max requests, window seconds). Login is keyed per client IP
# and per submitted username; writes and reads per authenticated user.
# RATE_LIMIT_READ / RATE_LIMIT_WRITE accept "limit,window_seconds" env overrides.
RATE_LIMIT_LOGIN = (5, 60)
RATE_LIMIT_LOGIN_USERNAME = (10, 60)
RATE_LIMIT_WRITE = RateLimitConfig.from_env(os.environ, "RATE_LIMIT_WRITE", (10, 60))
RATE_LIMIT_READ = RateLimitConfig.from_env(os.environ, "RATE_LIMIT_READ", (120, 60))
RATE_LIMIT_KEY_PREFIX = os.environ.get("RATE_LIMIT_KEY_PREFIX", "ratelimit")

# Input limits for session titles and message content; over-limit input is rejected
# with a 400 INVALID_INPUT error envelope. Defaults mirror the domain model.
MAX_SESSION_TITLE_LENGTH = int(
    os.environ.get("MAX_SESSION_TITLE_LENGTH", str(DEFAULT_MAX_SESSION_TITLE_LENGTH))
)
MAX_MESSAGE_CONTENT_LENGTH = int(
    os.environ.get("MAX_MESSAGE_CONTENT_LENGTH", str(DEFAULT_MAX_MESSAGE_CONTENT_LENGTH))
)


class RunTimingConfig:
    def from_env(self, environ: Mapping[str, str]) -> tuple[int, float]:
        raw_lease = environ.get("SESSION_RUN_LEASE_SECONDS", str(DEFAULT_RUN_LEASE_SECONDS))
        raw_timeout = environ.get("RUN_TIMEOUT_SECONDS", "300")
        message = (
            "Expected SESSION_RUN_LEASE_SECONDS > RUN_TIMEOUT_SECONDS > 0 "
            "(integer lease, finite timeout in seconds), "
            f"got SESSION_RUN_LEASE_SECONDS={raw_lease}, RUN_TIMEOUT_SECONDS={raw_timeout}"
        )
        try:
            lease = int(raw_lease)
            timeout = float(raw_timeout)
        except ValueError as error:
            raise RuntimeError(message) from error
        if not 0 < timeout < lease:
            raise RuntimeError(message)
        return lease, timeout


SESSION_RUN_LEASE_SECONDS, RUN_TIMEOUT_SECONDS = RunTimingConfig().from_env(os.environ)


class ContextBudgetConfig:
    """Derives the read-only input budget and context window from the shared env vars."""

    def from_env(self, environ: Mapping[str, str]) -> ContextBudget:
        window = self._positive(
            "CONTEXT_WINDOW_TOKENS",
            environ.get("CONTEXT_WINDOW_TOKENS", ""),
            DEFAULT_CONTEXT_WINDOW_TOKENS,
        )
        reserve = self._positive(
            "LLM_MAX_OUTPUT_TOKENS",
            environ.get("LLM_MAX_OUTPUT_TOKENS", ""),
            DEFAULT_OUTPUT_RESERVE_TOKENS,
        )
        raw_budget = environ.get("CONTEXT_MAX_TOKENS", "").strip()
        if raw_budget:
            budget = self._positive("CONTEXT_MAX_TOKENS", raw_budget, 0)
        else:
            budget = window - reserve
            if budget <= 0:
                raise InvalidContextBudget(
                    "CONTEXT_WINDOW_TOKENS must be greater than LLM_MAX_OUTPUT_TOKENS "
                    f"({window} <= {reserve})"
                )
        return ContextBudget(
            context_window_tokens=window,
            output_reserve_tokens=reserve,
            input_budget_tokens=budget,
        )

    @staticmethod
    def _positive(name: str, raw: str, default: int) -> int:
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError as error:
            raise InvalidContextBudget(
                f"{name}={raw!r} must be a positive integer"
            ) from error
        if value <= 0:
            raise InvalidContextBudget(f"{name}={raw!r} must be a positive integer")
        return value


# Read-only context window and input budget the workbench shows next to the user's
# compaction setting; agent-runtime reads the same variables for its own budget.
CONTEXT_BUDGET = ContextBudgetConfig().from_env(os.environ)

# AuditLog retention is 180 days; purging is an operational partition task.
AUDIT_RETENTION_DAYS = int(os.environ.get("AUDIT_RETENTION_DAYS", "180"))

# One-time first-administrator setup token. When empty, the control plane generates
# one from a secure RNG and persists it with the not-yet-initialised state; the
# operator-supplied value is used verbatim and must meet the minimum strength.
ADMIN_SETUP_TOKEN = os.environ.get("ADMIN_SETUP_TOKEN", "")

# OIDC (Authorization Code + PKCE). Disabled unless issuer and client id are set.
OIDC_ISSUER = os.environ.get("OIDC_ISSUER", "")
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "")
OIDC_REDIRECT_URI = os.environ.get("OIDC_REDIRECT_URI", "")
OIDC_SCOPES = os.environ.get("OIDC_SCOPES", "openid profile email")
OIDC_PROVIDER_NAME = os.environ.get("OIDC_PROVIDER_NAME", "oidc")
OIDC_POST_LOGIN_REDIRECT = os.environ.get("OIDC_POST_LOGIN_REDIRECT", "/")
OIDC_HTTP_TIMEOUT = float(os.environ.get("OIDC_HTTP_TIMEOUT", "5"))

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"redact": {"()": "sextans.common.RedactingFilter"}},
    "formatters": {
        "json": {
            "()": "sextans.common.JsonLogFormatter",
            "service": os.environ.get("SERVICE_NAME", "control-plane"),
        }
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "json",
            "filters": ["redact"],
        }
    },
    "root": {"handlers": ["console"], "level": os.environ.get("LOG_LEVEL", "INFO")},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

GOAL_WARN_AFTER = max(1, int(os.getenv("GOAL_WARN_AFTER", "3")))
GOAL_PAUSE_AFTER_WARNING = max(1, int(os.getenv("GOAL_PAUSE_AFTER_WARNING", "2")))
GOAL_RETRY_SECONDS = max(1, int(os.getenv("GOAL_RETRY_SECONDS", "5")))
GOAL_RETRY_LIMIT = max(0, int(os.getenv("GOAL_RETRY_LIMIT", "2")))
