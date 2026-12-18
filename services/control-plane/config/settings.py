from __future__ import annotations

import os
from pathlib import Path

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

MIDDLEWARE = [
    "adapter.web.middleware.RequestIDMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "adapter.web.middleware.SessionAuthMiddleware",
    "adapter.web.middleware.TenantMiddleware",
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


class DatabaseConfig:
    @staticmethod
    def postgres(schema: str) -> dict:
        return {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": _DB_NAME,
            "USER": _DB_USER,
            "PASSWORD": _DB_PASSWORD,
            "HOST": _DB_HOST,
            "PORT": _DB_PORT,
            "OPTIONS": {"options": f"-c search_path={schema},public"},
            "CONN_MAX_AGE": 60,
        }


DATABASES = {
    "default": DatabaseConfig.postgres("identity"),
    "session": DatabaseConfig.postgres("session"),
}

DATABASE_ROUTERS = ["adapter.db.router.ControlPlaneRouter"]

AUTH_PASSWORD_VALIDATORS = []
LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "false").lower() == "true"
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_TRUSTED_ORIGINS = [
    o for o in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if o
]

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["adapter.web.auth.DomainSessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "UNAUTHENTICATED_USER": None,
    "EXCEPTION_HANDLER": "adapter.web.errors.api_exception_handler",
}

SPECTACULAR_SETTINGS = {"TITLE": "Sextans Control Plane API", "VERSION": "0.1.0"}

AGENT_RUNTIME_URL = os.environ.get("AGENT_RUNTIME_URL", "http://localhost:8001")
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
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
EVENT_CONSUMER_GROUP = os.environ.get("EVENT_CONSUMER_GROUP", "control-plane")
EVENT_CLAIM_IDLE_MS = int(os.environ.get("EVENT_CLAIM_IDLE_MS", "60000"))

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"redact": {"()": "sextans_common.RedactingFilter"}},
    "formatters": {
        "json": {
            "format": '{"level":"%(levelname)s","logger":"%(name)s","message":"%(message)s"}',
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
