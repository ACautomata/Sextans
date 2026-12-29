from __future__ import annotations

from sextans.common.metrics import MetricsRegistry

ARCHIVE_RETRIEVAL_DURATION_BUCKETS = (
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
)
ARCHIVE_RETRIEVAL_ROW_BUCKETS = (0, 1, 5, 10, 20, 50, 100, 200, 500)
ARCHIVE_RETRIEVAL_BYTE_BUCKETS = (0, 256, 1024, 4096, 16384, 65536, 262144, 1048576)


class ArchiveRetrievalMetrics:
    """Prometheus metric families for canonical archive retrieval."""

    def __init__(
        self, registry: MetricsRegistry, mode: str = "bigram"
    ) -> None:
        self._mode = mode
        self._total = registry.counter(
            "sextans_archive_retrieval_total",
            "Total canonical archive retrieval calls by operation, mode and outcome",
            ("operation", "mode", "outcome"),
        )
        self._duration = registry.histogram(
            "sextans_archive_retrieval_duration_seconds",
            "Canonical archive retrieval latency in seconds",
            ("operation", "mode", "outcome"),
            ARCHIVE_RETRIEVAL_DURATION_BUCKETS,
        )
        self._rows = registry.histogram(
            "sextans_archive_retrieval_rows",
            "Canonical archive retrieval returned row count",
            ("operation", "mode"),
            ARCHIVE_RETRIEVAL_ROW_BUCKETS,
        )
        self._bytes = registry.histogram(
            "sextans_archive_retrieval_bytes",
            "Canonical archive retrieval returned bytes",
            ("operation", "mode"),
            ARCHIVE_RETRIEVAL_BYTE_BUCKETS,
        )

    def record_retrieval(
        self,
        *,
        operation: str,
        mode: str,
        outcome: str,
        duration_seconds: float,
        row_count: int = 0,
        bytes_returned: int = 0,
    ) -> None:
        labels = {"operation": operation, "mode": mode, "outcome": outcome}
        self._total.inc(labels)
        self._duration.observe(labels, max(0.0, duration_seconds))
        if outcome == "success":
            size_labels = {"operation": operation, "mode": mode}
            self._rows.observe(size_labels, float(row_count))
            self._bytes.observe(size_labels, float(bytes_returned))
