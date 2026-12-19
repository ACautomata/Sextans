from __future__ import annotations

import os
import time

from sextans_common import ServiceMetrics


class ControlPlaneMetrics:
    """Process-wide Prometheus metric set for the control-plane service."""

    _service_metrics: ServiceMetrics | None = None

    @classmethod
    def service(cls) -> ServiceMetrics:
        if cls._service_metrics is None:
            cls._service_metrics = ServiceMetrics(
                service=os.environ.get("SERVICE_NAME", "control-plane"),
                version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
            )
        return cls._service_metrics

    @classmethod
    def reset(cls) -> None:
        cls._service_metrics = None


class MetricsMiddleware:
    """Records request count, latency, and 5xx error rate for every HTTP request."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        started = time.monotonic()
        response = self.get_response(request)
        ControlPlaneMetrics.service().record_http(
            method=request.method,
            route=MetricsMiddleware.route_of(request),
            status=response.status_code,
            duration_seconds=time.monotonic() - started,
        )
        return response

    @staticmethod
    def route_of(request) -> str:
        match = getattr(request, "resolver_match", None)
        if match is not None and getattr(match, "route", None):
            return "/" + match.route
        return request.path
