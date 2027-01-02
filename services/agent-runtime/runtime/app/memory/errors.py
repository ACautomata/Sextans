from __future__ import annotations

from typing import Any


class MemoryError(Exception):
    """Base error for the runtime-owned log-first memory capability."""

    code = "MEMORY_ERROR"
    retryable = False

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def payload(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": {
                "code": self.code,
                "message": self.message,
                "retryable": self.retryable,
                "details": self.details,
            },
        }


class MemoryInvalidInput(MemoryError):
    code = "INVALID_INPUT"


class MemoryForbidden(MemoryError):
    code = "PERMISSION_DENIED"


class MemoryNotFound(MemoryError):
    code = "NOT_FOUND"


class MemoryInvalidReference(MemoryError):
    code = "INVALID_REFS"


class MemoryConflict(MemoryError):
    code = "CONFLICT"


class MemoryIdempotencyConflict(MemoryError):
    code = "IDEMPOTENCY_CONFLICT"


class MemoryPinnedBudgetExceeded(MemoryError):
    code = "PINNED_BUDGET_EXCEEDED"


class MemorySqlRejected(MemoryError):
    code = "SQL_REJECTED"


class MemoryIntegrityError(MemoryError):
    code = "INTEGRITY_ERROR"


class MemoryTimeout(MemoryError):
    code = "TIMEOUT"
    retryable = True


class MemoryUnavailable(MemoryError):
    code = "UPSTREAM_UNAVAILABLE"
    retryable = True
