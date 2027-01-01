from __future__ import annotations

import pytest
from sextans.common import (
    Counter,
    Gauge,
    LabelSet,
    MetricsRegistry,
    ServiceMetrics,
)


class TestMetrics:
    def test_counter_renders_prometheus_text_format(self) -> None:
        registry = MetricsRegistry()
        counter = registry.counter(
            "sextans_test_requests_total", "Total requests", ("service", "status")
        )
        counter.inc({"service": "api", "status": "200"})
        counter.inc({"service": "api", "status": "200"}, amount=2)
        counter.inc({"service": "api", "status": "500"})
        text = registry.render()
        assert "# HELP sextans_test_requests_total Total requests" in text
        assert "# TYPE sextans_test_requests_total counter" in text
        assert 'sextans_test_requests_total{service="api",status="200"} 3.0' in text
        assert 'sextans_test_requests_total{service="api",status="500"} 1.0' in text

    def test_gauge_supports_set_inc_dec_and_renders_without_labels(self) -> None:
        registry = MetricsRegistry()
        gauge = registry.gauge("sextans_test_connections", "Active connections")
        gauge.set(3)
        gauge.inc()
        gauge.dec(2)
        text = registry.render()
        assert "# TYPE sextans_test_connections gauge" in text
        assert "sextans_test_connections 2.0" in text

    def test_histogram_renders_cumulative_buckets_sum_and_count(self) -> None:
        registry = MetricsRegistry()
        histogram = registry.histogram(
            "sextans_test_duration_seconds",
            "Duration",
            ("service",),
            buckets=(0.1, 0.5, 1.0),
        )
        histogram.observe({"service": "api"}, 0.05)
        histogram.observe({"service": "api"}, 0.3)
        histogram.observe({"service": "api"}, 2.0)
        text = registry.render()
        assert "# TYPE sextans_test_duration_seconds histogram" in text
        assert 'sextans_test_duration_seconds_bucket{service="api",le="0.1"} 1' in text
        assert 'sextans_test_duration_seconds_bucket{service="api",le="0.5"} 2' in text
        assert 'sextans_test_duration_seconds_bucket{service="api",le="1.0"} 2' in text
        assert 'sextans_test_duration_seconds_bucket{service="api",le="+Inf"} 3' in text
        assert 'sextans_test_duration_seconds_sum{service="api"} 2.35' in text
        assert 'sextans_test_duration_seconds_count{service="api"} 3' in text

    def test_label_values_are_escaped(self) -> None:
        labels = LabelSet({"route": '/api/sessions/"x"\\y\nz'})
        rendered = labels.render()
        assert 'route="/api/sessions/\\"x\\"\\\\y\\nz"' in rendered

    def test_counter_rejects_unknown_label_names(self) -> None:
        counter = Counter("sextans_test_bad_total", "Bad", ("service",))
        with pytest.raises(ValueError):
            counter.inc({"service": "api", "extra": "nope"})

    def test_registry_returns_same_metric_for_repeated_declaration(self) -> None:
        registry = MetricsRegistry()
        first = registry.counter("sextans_test_same_total", "Same", ("service",))
        second = registry.counter("sextans_test_same_total", "Same", ("service",))
        assert first is second
        with pytest.raises(ValueError):
            registry.gauge("sextans_test_same_total", "Same", ("service",))

    def test_registry_rejects_invalid_metric_names(self) -> None:
        registry = MetricsRegistry()
        with pytest.raises(ValueError):
            registry.counter("bad-name", "Bad")

    def test_service_metrics_exposes_all_required_families(self) -> None:
        metrics = ServiceMetrics(service="agent-runtime", version="0.1.0")
        metrics.record_http(
            method="GET", route="/healthz", status=200, duration_seconds=0.012
        )
        metrics.record_http(
            method="POST", route="/internal/runs", status=500, duration_seconds=0.2
        )
        metrics.sse_connected()
        metrics.sse_connected()
        metrics.sse_disconnected()
        metrics.record_tool_call(tool="search_compounds", status="success", duration_seconds=0.4)
        metrics.record_llm_tokens(
            model="main-model", purpose="agent_main", prompt_tokens=10, completion_tokens=5
        )
        metrics.set_queue_depth(queue="knowledge_ingest", value=4)
        metrics.set_outbox_backlog(7)
        text = metrics.render()
        assert (
            'sextans_http_requests_total{method="GET",route="/healthz",'
            'service="agent-runtime",status="200"} 1.0'
        ) in text
        assert (
            'sextans_http_errors_total{method="POST",route="/internal/runs",'
            'service="agent-runtime",status="500"} 1.0'
        ) in text
        assert "sextans_http_request_duration_seconds_count" in text
        assert 'sextans_sse_connections{service="agent-runtime"} 1.0' in text
        assert (
            'sextans_tool_call_duration_seconds_count{service="agent-runtime",'
            'status="success",tool="search_compounds"} 1'
        ) in text
        assert (
            'sextans_llm_tokens_total{kind="prompt",model="main-model",'
            'purpose="agent_main",service="agent-runtime"} 10.0'
        ) in text
        assert (
            'sextans_llm_tokens_total{kind="completion",model="main-model",'
            'purpose="agent_main",service="agent-runtime"} 5.0'
        ) in text
        assert 'sextans_queue_depth{queue="knowledge_ingest",service="agent-runtime"} 4.0' in text
        assert 'sextans_outbox_backlog{service="agent-runtime"} 7.0' in text
        assert 'sextans_build_info{service="agent-runtime",version="0.1.0"} 1.0' in text

    def test_service_metrics_does_not_count_4xx_as_server_error(self) -> None:
        metrics = ServiceMetrics(service="control-plane")
        metrics.record_http(method="GET", route="/api/sessions", status=401, duration_seconds=0.01)
        text = metrics.render()
        assert "sextans_http_errors_total" not in text
        assert (
            'sextans_http_requests_total{method="GET",route="/api/sessions",'
            'service="control-plane",status="401"} 1.0'
        ) in text

    def test_service_metrics_content_type_is_prometheus_text(self) -> None:
        metrics = ServiceMetrics(service="control-plane")
        assert metrics.content_type == "text/plain; version=0.0.4; charset=utf-8"

    def test_histogram_ignores_negative_duration_bucket_bounds(self) -> None:
        registry = MetricsRegistry()
        histogram = registry.histogram("sextans_test_h", "H", buckets=(0.5,))
        histogram.observe({}, 0.1)
        assert 'sextans_test_h_bucket{le="0.5"} 1' in registry.render()

    def test_gauge_metric_type_is_gauge(self) -> None:
        gauge = Gauge("sextans_test_g", "G")
        gauge.set(1)
        assert "# TYPE sextans_test_g gauge" in gauge.render()
