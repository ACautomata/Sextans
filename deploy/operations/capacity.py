from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CapacityThresholds:
    """Explicit byte thresholds; crossing either threshold is externally visible."""

    warning_bytes: int = 1024**3
    fail_closed_bytes: int = 2 * 1024**3
    expected_total_bytes: int = 0

    @classmethod
    def from_values(cls, warning: int, fail_closed: int, expected_total: int = 0):
        if warning <= 0 or fail_closed <= warning or expected_total < 0:
            raise ValueError("capacity requires 0 < warning < fail_closed")
        return cls(warning, fail_closed, expected_total)

    def evaluate(self, used_bytes: int) -> dict[str, object]:
        if used_bytes < 0:
            raise ValueError("object storage usage cannot be negative")
        if self.expected_total_bytes:
            fail_closed = min(self.fail_closed_bytes, int(self.expected_total_bytes * 0.9))
            warning = min(self.warning_bytes, int(self.expected_total_bytes * 0.75))
        else:
            warning = self.warning_bytes
            fail_closed = self.fail_closed_bytes
        # Hard gate at the first conservative threshold: warning is a durable
        # operator signal and fail_closed additionally denotes hard capacity exhaustion.
        status = (
            "fail_closed"
            if used_bytes >= fail_closed
            else "warning"
            if used_bytes >= warning
            else "ok"
        )
        return {
            "status": status,
            "archive_writes_allowed": status == "ok",
            "used_bytes": used_bytes,
            "warning_bytes": warning,
            "fail_closed_bytes": fail_closed,
            "expected_total_bytes": self.expected_total_bytes,
            "automatic_deletion": False,
            "redis_expiry_is_retention_policy": False,
        }
