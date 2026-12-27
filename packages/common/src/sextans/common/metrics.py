from __future__ import annotations

import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

METRIC_NAME_PATTERN = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
LABEL_NAME_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)
PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


class LabelSet:
    """Ordered Prometheus label set with escaping for exposition format."""

    def __init__(self, labels: Mapping[str, str] | None = None) -> None:
        self._items = tuple((str(key), str(value)) for key, value in (labels or {}).items())

    @staticmethod
    def escape(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

    def key(self) -> tuple[tuple[str, str], ...]:
        return self._items

    def render(self) -> str:
        if not self._items:
            return ""
        inner = ",".join(f'{key}="{LabelSet.escape(value)}"' for key, value in self._items)
        return "{" + inner + "}"

    def with_label(self, name: str, value: str) -> LabelSet:
        return LabelSet({**dict(self._items), name: value})


class MetricValidator:
    """Validates metric and label names shared by all metric families."""

    def name(self, name: str) -> str:
        if not METRIC_NAME_PATTERN.match(name):
            raise ValueError(f"invalid metric name: {name!r}")
        return name

    def label_names(self, label_names: Iterable[str]) -> tuple[str, ...]:
        names = tuple(label_names)
        for name in names:
            if not LABEL_NAME_PATTERN.match(name):
                raise ValueError(f"invalid label name: {name!r}")
        return names

    def labels(
        self, label_names: tuple[str, ...], labels: Mapping[str, str] | None
    ) -> LabelSet:
        provided = dict(labels or {})
        unknown = set(provided) - set(label_names)
        if unknown:
            raise ValueError(f"unknown labels: {sorted(unknown)}")
        missing = set(label_names) - set(provided)
        if missing:
            raise ValueError(f"missing labels: {sorted(missing)}")
        return LabelSet(provided)


MetricValidation = MetricValidator()


class Counter:
    """Monotonically increasing Prometheus counter."""

    def __init__(self, name: str, help_text: str, label_names: Iterable[str] = ()) -> None:
        self._name = MetricValidation.name(name)
        self._help = help_text
        self._label_names = MetricValidation.label_names(label_names)
        self._values: dict[tuple[tuple[str, str], ...], float] = {}
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return self._name

    def inc(self, labels: Mapping[str, str] | None = None, amount: float = 1.0) -> None:
        key = MetricValidation.labels(self._label_names, labels).key()
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, labels: Mapping[str, str] | None = None) -> float:
        key = MetricValidation.labels(self._label_names, labels).key()
        with self._lock:
            return self._values.get(key, 0.0)

    def render(self) -> list[str]:
        with self._lock:
            snapshot = list(self._values.items())
        if not snapshot:
            return []
        lines = [f"# HELP {self._name} {self._help}", f"# TYPE {self._name} counter"]
        for key, value in snapshot:
            lines.append(f"{self._name}{LabelSet(dict(key)).render()} {value}")
        return lines


class Gauge:
    """Prometheus gauge that can be set, incremented, or decremented."""

    def __init__(self, name: str, help_text: str, label_names: Iterable[str] = ()) -> None:
        self._name = MetricValidation.name(name)
        self._help = help_text
        self._label_names = MetricValidation.label_names(label_names)
        self._values: dict[tuple[tuple[str, str], ...], float] = {}
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return self._name

    def set(self, value: float, labels: Mapping[str, str] | None = None) -> None:
        key = MetricValidation.labels(self._label_names, labels).key()
        with self._lock:
            self._values[key] = float(value)

    def inc(self, amount: float = 1.0, labels: Mapping[str, str] | None = None) -> None:
        key = MetricValidation.labels(self._label_names, labels).key()
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def dec(self, amount: float = 1.0, labels: Mapping[str, str] | None = None) -> None:
        self.inc(-amount, labels)

    def value(self, labels: Mapping[str, str] | None = None) -> float:
        key = MetricValidation.labels(self._label_names, labels).key()
        with self._lock:
            return self._values.get(key, 0.0)

    def render(self) -> list[str]:
        with self._lock:
            snapshot = list(self._values.items())
        if not snapshot:
            return []
        lines = [f"# HELP {self._name} {self._help}", f"# TYPE {self._name} gauge"]
        for key, value in snapshot:
            lines.append(f"{self._name}{LabelSet(dict(key)).render()} {value}")
        return lines


@dataclass
class HistogramSeries:
    """Accumulated bucket counts, sum, and count for one label combination."""

    buckets: list[int] = field(default_factory=list)
    total: float = 0.0
    count: int = 0


class Histogram:
    """Prometheus histogram with cumulative buckets, sum, and count."""

    def __init__(
        self,
        name: str,
        help_text: str,
        label_names: Iterable[str] = (),
        buckets: Iterable[float] = DEFAULT_BUCKETS,
    ) -> None:
        self._name = MetricValidation.name(name)
        self._help = help_text
        self._label_names = MetricValidation.label_names(label_names)
        self._buckets = tuple(sorted(float(bound) for bound in buckets))
        self._series: dict[tuple[tuple[str, str], ...], HistogramSeries] = {}
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return self._name

    def observe(self, labels: Mapping[str, str] | None, value: float) -> None:
        label_set = MetricValidation.labels(self._label_names, labels)
        key = label_set.key()
        with self._lock:
            series = self._series.get(key)
            if series is None:
                series = HistogramSeries(buckets=[0] * len(self._buckets))
                self._series[key] = series
            for index, bound in enumerate(self._buckets):
                if value <= bound:
                    series.buckets[index] += 1
            series.total += value
            series.count += 1

    def render(self) -> list[str]:
        with self._lock:
            snapshot = list(self._series.items())
        if not snapshot:
            return []
        lines = [f"# HELP {self._name} {self._help}", f"# TYPE {self._name} histogram"]
        for key, series in snapshot:
            labels = LabelSet(dict(key))
            for index, bound in enumerate(self._buckets):
                bucket_labels = labels.with_label("le", str(bound)).render()
                lines.append(f"{self._name}_bucket{bucket_labels} {series.buckets[index]}")
            inf_labels = labels.with_label("le", "+Inf").render()
            lines.append(f"{self._name}_bucket{inf_labels} {series.count}")
            lines.append(f"{self._name}_sum{labels.render()} {series.total}")
            lines.append(f"{self._name}_count{labels.render()} {series.count}")
        return lines


class MetricsRegistry:
    """In-process Prometheus text-format registry shared by one service."""

    def __init__(self) -> None:
        self._metrics: dict[str, Any] = {}
        self._lock = threading.Lock()

    @property
    def content_type(self) -> str:
        return PROMETHEUS_CONTENT_TYPE

    def counter(
        self, name: str, help_text: str, label_names: Iterable[str] = ()
    ) -> Counter:
        return self._register(name, lambda: Counter(name, help_text, label_names), Counter)

    def gauge(self, name: str, help_text: str, label_names: Iterable[str] = ()) -> Gauge:
        return self._register(name, lambda: Gauge(name, help_text, label_names), Gauge)

    def histogram(
        self,
        name: str,
        help_text: str,
        label_names: Iterable[str] = (),
        buckets: Iterable[float] = DEFAULT_BUCKETS,
    ) -> Histogram:
        return self._register(
            name, lambda: Histogram(name, help_text, label_names, buckets), Histogram
        )

    def _register(self, name: str, factory: Any, expected: type) -> Any:
        MetricValidation.name(name)
        with self._lock:
            existing = self._metrics.get(name)
            if existing is not None:
                if not isinstance(existing, expected):
                    raise ValueError(f"metric {name!r} already registered with another type")
                return existing
            metric = factory()
            self._metrics[name] = metric
            return metric

    def render(self) -> str:
        with self._lock:
            metrics = list(self._metrics.values())
        lines: list[str] = []
        for metric in metrics:
            lines.extend(metric.render())
        return "\n".join(lines) + ("\n" if lines else "")


class HttpMetrics:
    """Request count, latency, error count, and SSE connection metrics."""

    def __init__(self, registry: MetricsRegistry, service: str) -> None:
        self._service = service
        self._requests = registry.counter(
            "sextans_http_requests_total",
            "Total HTTP requests handled by the service",
            ("method", "route", "service", "status"),
        )
        self._duration = registry.histogram(
            "sextans_http_request_duration_seconds",
            "HTTP request latency in seconds",
            ("method", "route", "service"),
        )
        self._errors = registry.counter(
            "sextans_http_errors_total",
            "HTTP requests that failed with a 5xx status",
            ("method", "route", "service", "status"),
        )
        self._sse = registry.gauge(
            "sextans_sse_connections",
            "Currently open SSE connections",
            ("service",),
        )

    def record(self, *, method: str, route: str, status: int, duration_seconds: float) -> None:
        status_text = str(status)
        self._requests.inc(
            {"method": method, "route": route, "service": self._service, "status": status_text}
        )
        self._duration.observe(
            {"method": method, "route": route, "service": self._service}, duration_seconds
        )
        if status >= 500:
            self._errors.inc(
                {"method": method, "route": route, "service": self._service, "status": status_text}
            )

    def sse_connected(self) -> None:
        self._sse.inc(labels={"service": self._service})

    def sse_disconnected(self) -> None:
        self._sse.dec(labels={"service": self._service})


class ToolMetrics:
    """Tool call duration histogram keyed by tool name and outcome status."""

    def __init__(self, registry: MetricsRegistry, service: str) -> None:
        self._service = service
        self._duration = registry.histogram(
            "sextans_tool_call_duration_seconds",
            "Tool call execution duration in seconds",
            ("service", "status", "tool"),
        )

    def record(self, *, tool: str, status: str, duration_seconds: float) -> None:
        self._duration.observe(
            {"service": self._service, "status": status, "tool": tool}, duration_seconds
        )


class LlmTokenMetrics:
    """LLM token usage counters keyed by model, purpose, and token kind."""

    def __init__(self, registry: MetricsRegistry, service: str) -> None:
        self._service = service
        self._tokens = registry.counter(
            "sextans_llm_tokens_total",
            "LLM tokens consumed, keyed by model, purpose, and kind",
            ("kind", "model", "purpose", "service"),
        )

    def record(
        self,
        *,
        model: str,
        purpose: str,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
    ) -> None:
        for kind, amount in (("prompt", prompt_tokens), ("completion", completion_tokens)):
            if amount:
                self._tokens.inc(
                    {
                        "kind": kind,
                        "model": model,
                        "purpose": purpose,
                        "service": self._service,
                    },
                    float(amount),
                )


class QueueMetrics:
    """Queue depth and outbox backlog gauges."""

    def __init__(self, registry: MetricsRegistry, service: str) -> None:
        self._service = service
        self._queue_depth = registry.gauge(
            "sextans_queue_depth",
            "Pending items in a background queue",
            ("queue", "service"),
        )
        self._outbox_backlog = registry.gauge(
            "sextans_outbox_backlog",
            "Pending outbox events waiting to be relayed",
            ("service",),
        )

    def set_depth(self, queue: str, value: int) -> None:
        self._queue_depth.set(float(value), {"queue": queue, "service": self._service})

    def set_outbox_backlog(self, value: int) -> None:
        self._outbox_backlog.set(float(value), {"service": self._service})


class ServiceMetrics:
    """Standard Sextans metric set exposed by every service at /metrics."""

    def __init__(
        self,
        service: str,
        version: str = "0.1.0",
        registry: MetricsRegistry | None = None,
    ) -> None:
        self._registry = registry or MetricsRegistry()
        self._service = service
        self._http = HttpMetrics(self._registry, service)
        self._tools = ToolMetrics(self._registry, service)
        self._llm = LlmTokenMetrics(self._registry, service)
        self._queues = QueueMetrics(self._registry, service)
        self._build_info = self._registry.gauge(
            "sextans_build_info", "Service build information", ("service", "version")
        )
        self._build_info.set(1.0, {"service": service, "version": version})

    @property
    def registry(self) -> MetricsRegistry:
        return self._registry

    @property
    def content_type(self) -> str:
        return self._registry.content_type

    def record_http(self, *, method: str, route: str, status: int, duration_seconds: float) -> None:
        self._http.record(
            method=method, route=route, status=status, duration_seconds=duration_seconds
        )

    def sse_connected(self) -> None:
        self._http.sse_connected()

    def sse_disconnected(self) -> None:
        self._http.sse_disconnected()

    def record_tool_call(self, *, tool: str, status: str, duration_seconds: float) -> None:
        self._tools.record(tool=tool, status=status, duration_seconds=duration_seconds)

    def record_llm_tokens(
        self,
        *,
        model: str,
        purpose: str,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
    ) -> None:
        self._llm.record(
            model=model,
            purpose=purpose,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )

    def set_queue_depth(self, queue: str, value: int) -> None:
        self._queues.set_depth(queue, value)

    def set_outbox_backlog(self, value: int) -> None:
        self._queues.set_outbox_backlog(value)

    def render(self) -> str:
        return self._registry.render()


__all__ = [
    "Counter",
    "DEFAULT_BUCKETS",
    "Gauge",
    "Histogram",
    "HistogramSeries",
    "HttpMetrics",
    "LabelSet",
    "LlmTokenMetrics",
    "MetricValidation",
    "MetricsRegistry",
    "PROMETHEUS_CONTENT_TYPE",
    "QueueMetrics",
    "ServiceMetrics",
    "ToolMetrics",
]
