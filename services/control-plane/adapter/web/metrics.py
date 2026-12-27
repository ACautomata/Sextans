from __future__ import annotations

import os
import time

from sextans.common import ServiceMetrics


class ControlPlaneMetricRegistry:
    """Process-wide Prometheus metric set for the control-plane service."""

    def __init__(self) -> None:
        self._service_metrics: ServiceMetrics | None = None

    def service(self) -> ServiceMetrics:
        if self._service_metrics is None:
            self._service_metrics = ServiceMetrics(
                service=os.environ.get("SERVICE_NAME", "control-plane"),
                version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
            )
        return self._service_metrics

    def reset(self) -> None:
        self._service_metrics = None


ControlPlaneMetrics = ControlPlaneMetricRegistry()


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
