from __future__ import annotations

import os

from sextans.common import ServiceMetrics

COMPACTION_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)
COMPACTION_TOKEN_BUCKETS = (500, 1000, 2000, 4000, 8000, 16000, 32000, 64000, 128000)
COMPACTION_RATIO_BUCKETS = (0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0)


class RuntimeMetricSet:
    """Process-wide Prometheus metric set for the agent-runtime service."""

    def __init__(self) -> None:
        self._service_metrics: ServiceMetrics | None = None

    def service(self) -> ServiceMetrics:
        if self._service_metrics is None:
            self._service_metrics = ServiceMetrics(
                service=os.environ.get("SERVICE_NAME", "agent-runtime"),
                version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
            )
        return self._service_metrics

    def reset(self) -> None:
        self._service_metrics = None

    def record_tool_call(self, *, tool: str, status: str, duration_seconds: float) -> None:
        self.service().record_tool_call(
            tool=tool, status=status, duration_seconds=duration_seconds
        )

    def record_llm_tokens(
        self,
        *,
        model: str,
        purpose: str,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
    ) -> None:
        self.service().record_llm_tokens(
            model=model,
            purpose=purpose,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )

    def record_compaction(
        self,
        *,
        trigger_source: str,
        outcome: str,
        duration_seconds: float | None = None,
        tokens_before: int | None = None,
        tokens_after: int | None = None,
        compression_ratio: float | None = None,
        reason_code: str | None = None,
        circuit_opened: bool = False,
    ) -> None:
        """Record one compaction outcome with low-cardinality labels only."""
        registry = self.service().registry
        labels = {"trigger_source": trigger_source, "outcome": outcome}
        registry.counter(
            "sextans_compaction_total",
            "Total deterministic context compaction decisions by source and outcome",
            ("trigger_source", "outcome"),
        ).inc(labels)
        if duration_seconds is not None:
            registry.histogram(
                "sextans_compaction_duration_seconds",
                "Synchronous context compaction duration in seconds",
                ("trigger_source", "outcome"),
                COMPACTION_DURATION_BUCKETS,
            ).observe(labels, duration_seconds)
        source_label = {"trigger_source": trigger_source}
        if tokens_before is not None:
            registry.histogram(
                "sextans_compaction_tokens_before",
                "Estimated prompt tokens before context compaction",
                ("trigger_source",),
                COMPACTION_TOKEN_BUCKETS,
            ).observe(source_label, float(tokens_before))
        if tokens_after is not None:
            registry.histogram(
                "sextans_compaction_tokens_after",
                "Estimated prompt tokens after context compaction",
                ("trigger_source",),
                COMPACTION_TOKEN_BUCKETS,
            ).observe(source_label, float(tokens_after))
        if compression_ratio is not None:
            registry.histogram(
                "sextans_compaction_compression_ratio",
                "Ratio of prompt tokens after to before context compaction",
                ("trigger_source",),
                COMPACTION_RATIO_BUCKETS,
            ).observe(source_label, compression_ratio)
        if reason_code is not None:
            registry.counter(
                "sextans_compaction_failures_total",
                "Total failed context compaction attempts by reason code",
                ("trigger_source", "reason_code"),
            ).inc(
                {"trigger_source": trigger_source, "reason_code": reason_code}
            )
        if circuit_opened:
            registry.counter(
                "sextans_compaction_circuit_open_total",
                "Total times a thread compaction circuit breaker opened",
                ("trigger_source",),
            ).inc(source_label)


RuntimeMetrics = RuntimeMetricSet()

