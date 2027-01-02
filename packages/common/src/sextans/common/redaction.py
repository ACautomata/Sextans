from __future__ import annotations

import re
import traceback
from typing import Any


class RedactingFilter:
    """Logging filter that masks credentials and personal data in log records."""

    BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
    SENSITIVE_KEYS = (
        r"password|passwd|secret|secret_key|private_key|token|refresh_token|"
        r"api_key|apikey|authorization|cookie|csrf_token|sessionid|code_verifier|"
        r"client_secret"
    )
    KEY_VALUE_PATTERN = re.compile(
        rf"(?i)\b({SENSITIVE_KEYS})\b(\s*[=:]\s*)"
        r"(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
    )
    JSON_KEY_VALUE_PATTERN = re.compile(
        rf'(?i)("(?:{SENSITIVE_KEYS})"\s*:\s*)'
        r'("(?:[^"\\]|\\.)*"|[^\s,}]+)'
    )
    URL_CREDENTIAL_PATTERN = re.compile(
        r"(?i)\b(postgresql|postgres|redis|rediss|amqp|amqps|https?)://"
        r"([^:/@\s]*):([^@\s]+)@"
    )
    # A key is sensitive only when the whole key is a sensitive name, optionally
    # prefixed with snake_case qualifiers (``access_token``, ``my_secret_key``).
    # Anchoring keeps non-secret metrics such as ``token_usage`` readable.
    SENSITIVE_KEY_PATTERN = re.compile(
        r"(?i)^(?:.*[-_])?(?:password|passwd|password_hash|secret|secret_key|"
        r"private_key|token|api_key|apikey|authorization|authorization_code|cookie|"
        r"csrf|csrf_token|sessionid|session_key|code_verifier|credential|credentials)$"
    )
    EMAIL_PATTERN = re.compile(
        r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})"
    )
    # Phone numbers must stand alone: a digit run inside a longer alphanumeric
    # token (for example a SHA-256 digest or a UUID) is an identifier, not a phone.
    PHONE_PATTERN = re.compile(r"(?<![0-9A-Za-z])(1[3-9]\d)\d{4}(\d{4})(?![0-9A-Za-z])")
    STANDARD_ATTRIBUTES = frozenset(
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

    @staticmethod
    def redact(text: str) -> str:
        masked = RedactingFilter.BEARER_PATTERN.sub("Bearer [REDACTED]", text)
        masked = RedactingFilter.URL_CREDENTIAL_PATTERN.sub(r"\1://\2:[REDACTED]@", masked)
        masked = RedactingFilter.JSON_KEY_VALUE_PATTERN.sub(r'\1"[REDACTED]"', masked)
        masked = RedactingFilter.KEY_VALUE_PATTERN.sub(r"\1\2[REDACTED]", masked)
        masked = RedactingFilter.PHONE_PATTERN.sub(r"\1****\2", masked)
        masked = RedactingFilter.EMAIL_PATTERN.sub(r"\1***@\2", masked)
        return masked

    @staticmethod
    def redact_value(value: Any) -> Any:
        if isinstance(value, str):
            return RedactingFilter.redact(value)
        if isinstance(value, dict):
            redacted_mapping: dict[Any, Any] = {}
            for key, item in value.items():
                if (
                    isinstance(key, str)
                    and RedactingFilter.SENSITIVE_KEY_PATTERN.match(key)
                    and item is not None
                ):
                    redacted_mapping[key] = "[REDACTED]"
                else:
                    redacted_mapping[key] = RedactingFilter.redact_value(item)
            return redacted_mapping
        if isinstance(value, list):
            return [RedactingFilter.redact_value(item) for item in value]
        if isinstance(value, tuple):
            return tuple(RedactingFilter.redact_value(item) for item in value)
        return value

    def filter(self, record: Any) -> bool:
        message = str(record.getMessage())
        redacted = self.redact(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = self.redact(
                "".join(traceback.format_exception(*record.exc_info))
            )
        for key, value in list(record.__dict__.items()):
            if key in self.STANDARD_ATTRIBUTES:
                continue
            if self.SENSITIVE_KEY_PATTERN.match(key):
                if value is not None:
                    setattr(record, key, "[REDACTED]")
                continue
            redacted_value = self.redact_value(value)
            if redacted_value != value:
                setattr(record, key, redacted_value)
        return True


__all__ = ["RedactingFilter"]
