from __future__ import annotations

from dataclasses import dataclass


class ObjectCapacityExceeded(RuntimeError):
    pass


@dataclass(frozen=True)
class ArchiveCapacityPolicy:
    """Hard, operator-defined capacity gate; no retention or deletion side effect."""

    warning_bytes: int
    fail_closed_bytes: int

    def __post_init__(self) -> None:
        if self.warning_bytes <= 0 or self.fail_closed_bytes <= self.warning_bytes:
            raise ValueError("archive capacity requires 0 < warning < fail_closed")

    def before_write(self, used_bytes: int) -> None:
        if used_bytes < 0:
            raise ObjectCapacityExceeded("archive capacity is unavailable")
        if used_bytes >= self.fail_closed_bytes:
            raise ObjectCapacityExceeded(
                f"archive capacity exhausted: used_bytes={used_bytes} "
                f"fail_closed_bytes={self.fail_closed_bytes}; no objects were deleted"
            )
        if used_bytes >= self.warning_bytes:
            raise ObjectCapacityExceeded(
                f"archive capacity warning requires expansion: used_bytes={used_bytes} "
                f"warning_bytes={self.warning_bytes}; new side effects are blocked"
            )
