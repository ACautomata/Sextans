from __future__ import annotations

import os

from sextans_common import ServiceMetrics


class RuntimeMetrics:
    """Process-wide Prometheus metric set for the agent-runtime service."""

    _service_metrics: ServiceMetrics | None = None

    @classmethod
    def service(cls) -> ServiceMetrics:
        if cls._service_metrics is None:
            cls._service_metrics = ServiceMetrics(
                service=os.environ.get("SERVICE_NAME", "agent-runtime"),
                version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
            )
        return cls._service_metrics

    @classmethod
    def reset(cls) -> None:
        cls._service_metrics = None

    @classmethod
    def record_tool_call(cls, *, tool: str, status: str, duration_seconds: float) -> None:
        cls.service().record_tool_call(
            tool=tool, status=status, duration_seconds=duration_seconds
        )

    @classmethod
    def record_llm_tokens(
        cls,
        *,
        model: str,
        purpose: str,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
    ) -> None:
        cls.service().record_llm_tokens(
            model=model,
            purpose=purpose,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
