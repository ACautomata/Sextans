from __future__ import annotations

import json
import logging
import sys

from sextans.common import JsonLogFormatter, LogContext, LoggingSetup, RedactingFilter


class TestStructuredLogging:
    def make_record(self, 
        msg: str, *, args=(), level=logging.INFO, exc_info=None, **extra
    ) -> logging.LogRecord:
        record = logging.LogRecord(
            name="sextans.test",
            level=level,
            pathname=__file__,
            lineno=1,
            msg=msg,
            args=args,
            exc_info=exc_info,
        )
        for key, value in extra.items():
            setattr(record, key, value)
        return record

    def test_json_formatter_emits_structured_fields_and_context(self) -> None:
        tokens = LogContext.bind(request_id="req-1", tenant_id="tenant-1", session_id="sess-1")
        try:
            formatter = JsonLogFormatter(service="agent-runtime")
            record = self.make_record("tool call finished", duration_ms=42, tool="search_compounds")
            payload = json.loads(formatter.format(record))
        finally:
            LogContext.reset(tokens)
        assert payload["level"] == "INFO"
        assert payload["service"] == "agent-runtime"
        assert payload["logger"] == "sextans.test"
        assert payload["message"] == "tool call finished"
        assert payload["request_id"] == "req-1"
        assert payload["tenant_id"] == "tenant-1"
        assert payload["session_id"] == "sess-1"
        assert payload["duration_ms"] == 42
        assert payload["tool"] == "search_compounds"
        assert "timestamp" in payload

    def test_json_formatter_prefers_record_fields_over_context(self) -> None:
        tokens = LogContext.bind(request_id="ctx-req")
        try:
            formatter = JsonLogFormatter(service="control-plane")
            record = self.make_record("request", request_id="record-req")
            payload = json.loads(formatter.format(record))
        finally:
            LogContext.reset(tokens)
        assert payload["request_id"] == "record-req"

    def test_log_context_reset_restores_previous_values(self) -> None:
        outer = LogContext.bind(request_id="outer")
        inner = LogContext.bind(request_id="inner")
        assert LogContext.snapshot()["request_id"] == "inner"
        LogContext.reset(inner)
        assert LogContext.snapshot()["request_id"] == "outer"
        LogContext.reset(outer)
        assert LogContext.snapshot()["request_id"] is None

    def test_redacting_filter_masks_extra_fields_and_exception_text(self) -> None:
        try:
            raise ValueError("connect postgresql://user:supersecret@db:5432/sextans failed")
        except ValueError:
            exc_info = sys.exc_info()
        record = self.make_record(
            "failed with password=hunter2",
            exc_info=exc_info,
            detail="Authorization: Bearer secret.token.value",
            secret_key="topsecret",
        )
        assert RedactingFilter().filter(record) is True
        assert "hunter2" not in record.getMessage()
        assert "secret.token.value" not in record.detail
        assert record.secret_key == "[REDACTED]"
        assert "supersecret" not in (record.exc_text or "")

    def test_redacting_filter_masks_database_url_credentials(self) -> None:
        record = self.make_record(
            "connecting to postgresql://control_plane:cp-pass@postgres:5432/sextans "
            "and redis://:redis-pass@redis:6379/0"
        )
        RedactingFilter().filter(record)
        message = record.getMessage()
        assert "cp-pass" not in message
        assert "redis-pass" not in message
        assert "postgresql://control_plane:[REDACTED]@postgres:5432/sextans" in message

    def test_logging_setup_configures_json_stdout_handler_with_redaction(self) -> None:
        LoggingSetup.configure(service="knowledge-ingest", level="INFO")
        root = logging.getLogger()
        assert len(root.handlers) == 1
        handler = root.handlers[0]
        assert isinstance(handler.formatter, JsonLogFormatter)
        assert any(isinstance(f, RedactingFilter) for f in handler.filters)
        assert logging.getLogger("uvicorn.access").propagate is True
        assert logging.getLogger("uvicorn.access").handlers == []

    def test_formatter_renders_exception_field(self) -> None:
        try:
            raise RuntimeError("boom password=leaked")
        except RuntimeError:
            exc_info = sys.exc_info()
        formatter = JsonLogFormatter(service="control-plane")
        record = self.make_record("unhandled error", exc_info=exc_info)
        RedactingFilter().filter(record)
        payload = json.loads(formatter.format(record))
        assert "RuntimeError: boom" in payload["exception"]
        assert "leaked" not in payload["exception"]

    def test_redacting_filter_masks_json_formatted_secrets_in_message(self) -> None:
        record = self.make_record(
            'login {"password": "hunter2", "token": "abc", "token_usage": 12, "user": "alice"}'
        )
        assert RedactingFilter().filter(record) is True
        message = record.getMessage()
        assert "hunter2" not in message
        assert "abc" not in message
        payload = json.loads(message.removeprefix("login "))
        assert payload == {
            "password": "[REDACTED]",
            "token": "[REDACTED]",
            "token_usage": 12,
            "user": "alice",
        }

    def test_redacting_filter_masks_compact_json_secrets_in_string_fields(self) -> None:
        record = self.make_record(
            "event", body='{"password":"hunter2","token":"abc","token_usage":12}'
        )
        RedactingFilter().filter(record)
        assert "hunter2" not in record.body
        assert "abc" not in record.body
        assert json.loads(record.body) == {
            "password": "[REDACTED]",
            "token": "[REDACTED]",
            "token_usage": 12,
        }

    def test_redacting_filter_masks_secrets_in_nested_json_fields(self) -> None:
        formatter = JsonLogFormatter(service="control-plane")
        record = self.make_record(
            "request body",
            payload={"password": "hunter2", "token": "abc", "user": "alice"},
        )
        RedactingFilter().filter(record)
        payload = json.loads(formatter.format(record))
        assert payload["payload"] == {
            "password": "[REDACTED]",
            "token": "[REDACTED]",
            "user": "alice",
        }
