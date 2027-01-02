from __future__ import annotations

from datetime import UTC, datetime


class Clock:
    """Wall-clock time source for scheduling and retirement deadlines.

    Tests replace the process clock to advance time without sleeping.
    """

    def now(self) -> datetime:
        return datetime.now(UTC)

    def timestamp(self) -> float:
        return self.now().timestamp()


CLOCK = Clock()
