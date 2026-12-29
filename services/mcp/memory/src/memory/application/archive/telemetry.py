from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Protocol, TypeVar

from memory.application.archive.repository import ArchiveMetricsRecorder


class ArchiveMeasuredOutput(Protocol):
    row_count: int
    bytes_returned: int


_TOutput = TypeVar("_TOutput", bound=ArchiveMeasuredOutput)


class ArchiveRetrievalTelemetry:
    """Records archive retrieval success/error metrics around one operation call."""

    def __init__(self, metrics: ArchiveMetricsRecorder | None) -> None:
        self._metrics = metrics

    def record(
        self,
        operation: str,
        mode: str,
        outcome: str,
        started: float,
        row_count: int = 0,
        bytes_returned: int = 0,
    ) -> None:
        if self._metrics is not None:
            self._metrics.record_retrieval(
                operation=operation,
                mode=mode,
                outcome=outcome,
                duration_seconds=max(0.0, time.monotonic() - started),
                row_count=row_count,
                bytes_returned=bytes_returned,
            )

    async def measure(
        self,
        operation: str,
        mode: str,
        work: Callable[[], Awaitable[_TOutput]],
    ) -> _TOutput:
        started = time.monotonic()
        try:
            result = await work()
        except Exception:
            self.record(operation, mode, "error", started)
            raise
        self.record(
            operation,
            mode,
            "success",
            started,
            result.row_count,
            result.bytes_returned,
        )
        return result
