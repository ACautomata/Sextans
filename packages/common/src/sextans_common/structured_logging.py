from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Sequence
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any

from sextans_common.redaction import RedactingFilter

REQUEST_ID: ContextVar[str | None] = ContextVar("sextans_request_id", default=None)
TENANT_ID: ContextVar[str | None] = ContextVar("sextans_tenant_id", default=None)
SESSION_ID: ContextVar[str | None] = ContextVar("sextans_session_id", default=None)


class LogContext:
    """Request-scoped logging context propagated through contextvars."""

    @staticmethod
    def bind(
        *,
        request_id: str | None = None,
        tenant_id: str | None = None,
        session_id: str | None = None,
    ) -> list[Token[str | None]]:
        tokens: list[Token[str | None]] = []
        if request_id is not None:
            tokens.append(REQUEST_ID.set(request_id))
        if tenant_id is not None:
            tokens.append(TENANT_ID.set(tenant_id))
        if session_id is not None:
            tokens.append(SESSION_ID.set(session_id))
        return tokens

    @staticmethod
    def reset(tokens: Sequence[Token[str | None]]) -> None:
        for token in reversed(list(tokens)):
            token.var.reset(token)

    @staticmethod
    def snapshot() -> dict[str, str | None]:
        return {
            "request_id": REQUEST_ID.get(),
            "tenant_id": TENANT_ID.get(),
            "session_id": SESSION_ID.get(),
        }

    @staticmethod
    def clear() -> None:
        REQUEST_ID.set(None)
        TENANT_ID.set(None)
        SESSION_ID.set(None)

    @staticmethod
    def bound(
        *,
        request_id: str | None = None,
        tenant_id: str | None = None,
        session_id: str | None = None,
    ) -> LogContextScope:
        return LogContextScope(
            request_id=request_id, tenant_id=tenant_id, session_id=session_id
        )


class LogContextScope:
    """Context manager that binds request log context and restores it on exit."""

    def __init__(
        self,
        *,
        request_id: str | None = None,
        tenant_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        self._tokens = LogContext.bind(
            request_id=request_id, tenant_id=tenant_id, session_id=session_id
        )

    def __enter__(self) -> LogContextScope:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        LogContext.reset(self._tokens)
        return False


class JsonLogFormatter(logging.Formatter):
    """Formats log records as one JSON object per line with request context."""

    RESERVED_ATTRIBUTES = frozenset(
        {
            "args",
            "asctime",
            "created",
            "exc_info",
            "exc_text",
            "filename",
            "funcName",
            "levelname",
            "levelno",
            "lineno",
            "message",
            "module",
            "msecs",
            "msg",
            "name",
            "pathname",
            "process",
            "processName",
            "relativeCreated",
            "stack_info",
            "taskName",
            "thread",
            "threadName",
        }
    )

    def __init__(self, service: str = "sextans", level: str | None = None) -> None:
        super().__init__()
        self._service = service
        self._level = level

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "service": getattr(record, "service", self._service),
            "logger": record.name,
            "message": record.getMessage(),
        }
        context = LogContext.snapshot()
        for key in ("request_id", "tenant_id", "session_id"):
            value = getattr(record, key, None) or context.get(key)
            if value:
                payload[key] = value
        for key, value in record.__dict__.items():
            if key in self.RESERVED_ATTRIBUTES or key in payload:
                continue
            payload[key] = value
        if record.exc_info:
            payload["exception"] = record.exc_text or self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class LoggingSetup:
    """Configures stdout JSON logging with redaction for every service."""

    UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")

    @staticmethod
    def configure(service: str, level: str | None = None) -> None:
        root = logging.getLogger()
        root.setLevel(level or os.environ.get("LOG_LEVEL", "INFO"))
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonLogFormatter(service=service))
        handler.addFilter(RedactingFilter())
        root.handlers = [handler]
        for name in LoggingSetup.UVICORN_LOGGERS:
            logger = logging.getLogger(name)
            logger.handlers = []
            logger.propagate = True

    @staticmethod
    def configure_from_env(default_service: str) -> None:
        LoggingSetup.configure(os.environ.get("SERVICE_NAME", default_service))


__all__ = [
    "JsonLogFormatter",
    "LogContext",
    "LogContextScope",
    "LoggingSetup",
    "REQUEST_ID",
    "SESSION_ID",
    "TENANT_ID",
]
