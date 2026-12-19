from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from sextans_common.metrics import PROMETHEUS_CONTENT_TYPE, MetricsRegistry

logger = logging.getLogger(__name__)


class HealthProbe:
    """Liveness, readiness, and metrics surface shared by worker processes."""

    def __init__(
        self,
        service: str,
        metrics: MetricsRegistry,
        readiness: Callable[[], Mapping[str, str]],
        liveness: Callable[[], bool] | None = None,
    ) -> None:
        self._service = service
        self._metrics = metrics
        self._readiness = readiness
        self._liveness = liveness or (lambda: True)

    @property
    def service(self) -> str:
        return self._service

    def liveness_response(self) -> tuple[int, dict[str, Any]]:
        healthy = bool(self._liveness())
        return (
            200 if healthy else 503,
            {"status": "ok" if healthy else "error", "service": self._service},
        )

    def readiness_response(self) -> tuple[int, dict[str, Any]]:
        try:
            checks = {str(key): str(value) for key, value in self._readiness().items()}
        except Exception:
            logger.exception("readiness check failed service=%s", self._service)
            return 503, {
                "status": "degraded",
                "service": self._service,
                "checks": {"readiness": "error"},
            }
        healthy = all(value == "ok" for value in checks.values())
        return (
            200 if healthy else 503,
            {
                "status": "ok" if healthy else "degraded",
                "service": self._service,
                "checks": checks,
            },
        )

    def metrics_text(self) -> str:
        return self._metrics.render()


class HealthRequestHandler(BaseHTTPRequestHandler):
    """Serves /healthz, /readyz, and /metrics for worker HTTP endpoints."""

    server: HealthHttpServer

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        probe = self.server.probe
        if path == "/healthz":
            status, payload = probe.liveness_response()
            self._send_json(status, payload)
        elif path == "/readyz":
            status, payload = probe.readiness_response()
            self._send_json(status, payload)
        elif path == "/metrics":
            self._send(200, PROMETHEUS_CONTENT_TYPE, probe.metrics_text().encode("utf-8"))
        else:
            self._send_json(404, {"status": "not_found"})

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, "application/json", body)

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("health endpoint %s", format % args)


class HealthHttpServer(ThreadingHTTPServer):
    """Threaded HTTP server bound to a HealthProbe."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], probe: HealthProbe) -> None:
        self.probe = probe
        super().__init__(address, HealthRequestHandler)


class HealthEndpoint:
    """Runs a HealthHttpServer on a background daemon thread."""

    def __init__(self, probe: HealthProbe, host: str = "0.0.0.0", port: int = 0) -> None:
        self._probe = probe
        self._host = host
        self._port = port
        self._server: HealthHttpServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self._port

    @property
    def base_url(self) -> str:
        host = "127.0.0.1" if self._host in ("0.0.0.0", "::") else self._host
        return f"http://{host}:{self._port}"

    def start(self) -> HealthEndpoint:
        self._server = HealthHttpServer((self._host, self._port), self._probe)
        self._port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name=f"health-{self._probe.service}",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


__all__ = [
    "HealthEndpoint",
    "HealthHttpServer",
    "HealthProbe",
    "HealthRequestHandler",
]
