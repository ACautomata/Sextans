from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

REDACTED = "[REDACTED]"

CREDENTIAL_KEYS = frozenset(
    {
        "password",
        "passwd",
        "password_hash",
        "secret",
        "token",
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "set-cookie",
        "csrf",
        "csrf_token",
        "csrftoken",
        "session_key",
        "sessionid",
        "code_verifier",
        "authorization_code",
        "credential",
        "credentials",
    }
)
CREDENTIAL_SUFFIXES = ("_token", "_secret", "_password", "_passwd", "_credential", "_verifier")

# Business payloads never enter the audit log; only resource ids do.
PAYLOAD_KEYS = frozenset(
    {
        "content",
        "prompt",
        "prompts",
        "system_prompt",
        "llm_prompt",
        "messages",
        "history",
        "conversation",
        "payload",
        "formulation",
        "formulations",
        "molecules",
        "molecule",
        "compound",
        "compounds",
        "smiles",
        "components",
        "recipe",
        "text",
        "body",
        "query",
        "instruction",
        "draft",
        "input",
        "output",
        "artifact_payload",
        "handoff_payload",
    }
)
PII_KEYS = frozenset(
    {
        "email",
        "phone",
        "mobile",
        "telephone",
        "display_name",
        "username",
        "full_name",
        "real_name",
        "address",
        "ip",
        "ip_address",
    }
)

_EMAIL_PATTERN = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_PHONE_PATTERN = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_KEY_VALUE_PATTERN = re.compile(
    r"(?i)\b(password|passwd|secret|token|api_key|apikey|authorization|cookie|"
    r"csrf_token|sessionid|code_verifier|client_secret)\b(\s*[=:]\s*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)


class AuditRedactor:
    """Masks credentials and personal data, and drops business payloads."""

    @staticmethod
    def mask_email(value: str) -> str:
        match = _EMAIL_PATTERN.search(value)
        if not match:
            return value
        local, domain = match.group(1), match.group(2)
        return f"{local}***@{domain}"

    @staticmethod
    def mask_phone(value: str) -> str:
        return _PHONE_PATTERN.sub(r"\1****\2", value)

    @staticmethod
    def mask_text(value: str) -> str:
        masked = _BEARER_PATTERN.sub(f"Bearer {REDACTED}", value)
        masked = _KEY_VALUE_PATTERN.sub(rf"\1\2{REDACTED}", masked)
        masked = _PHONE_PATTERN.sub(r"\1****\2", masked)
        masked = _EMAIL_PATTERN.sub(r"\1***@\2", masked)
        return masked

    @staticmethod
    def mask_personal(value: Any) -> Any:
        if not isinstance(value, str):
            return REDACTED
        if "@" in value:
            return AuditRedactor.mask_email(value)
        if value.isdigit():
            return AuditRedactor.mask_phone(value)
        if len(value) <= 1:
            return "***"
        return f"{value[0]}***"

    @staticmethod
    def is_credential_key(key: str) -> bool:
        lowered = key.lower()
        return lowered in CREDENTIAL_KEYS or lowered.endswith(CREDENTIAL_SUFFIXES)

    @staticmethod
    def redact_value(value: Any) -> Any:
        if isinstance(value, Mapping):
            return AuditRedactor.redact_detail(value)
        if isinstance(value, list | tuple):
            return [AuditRedactor.redact_value(item) for item in value]
        if isinstance(value, str):
            return AuditRedactor.mask_text(value)
        return value

    @staticmethod
    def redact_detail(detail: Mapping[str, Any] | None) -> dict[str, Any]:
        if not isinstance(detail, Mapping):
            return {}
        redacted: dict[str, Any] = {}
        for key, value in detail.items():
            lowered = str(key).lower()
            if AuditRedactor.is_credential_key(lowered):
                redacted[key] = REDACTED
            elif lowered in PAYLOAD_KEYS:
                continue
            elif lowered in PII_KEYS:
                redacted[key] = AuditRedactor.mask_personal(value)
            else:
                redacted[key] = AuditRedactor.redact_value(value)
        return redacted
