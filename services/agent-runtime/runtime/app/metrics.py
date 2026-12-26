from __future__ import annotations

import os

from sextans.common import ServiceMetrics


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


RuntimeMetrics = RuntimeMetricSet()

