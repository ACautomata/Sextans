import logging

import jwt
import pytest
from sextans.common import InternalToken, RedactingFilter, SessionEventStream, Uuid7


class TestCommonPackage:
    def test_uuid7_is_version_7_and_unique(self) -> None:
        ids = [Uuid7.new() for _ in range(100)]
        assert all(i.version == 7 for i in ids)
        assert len(set(ids)) == 100

    def test_internal_token_roundtrip(self) -> None:
        token = InternalToken.issue(
            secret="s", tenant_id="t", user_id="u", request_id="r", scope="runtime:run"
        )
        payload = InternalToken.verify(token, secret="s", required_scope="runtime:run")
        assert payload["tenant_id"] == "t"
        assert payload["scope"] == "runtime:run"

    def test_internal_token_carries_optional_role_claim(self) -> None:
        token = InternalToken.issue(
            secret="s",
            tenant_id="t",
            user_id="u",
            request_id="r",
            scope="mcp:knowledge",
            role="admin",
        )
        payload = InternalToken.verify(token, secret="s", required_scope="mcp:knowledge")
        assert payload["role"] == "admin"
        plain = InternalToken.issue(
            secret="s", tenant_id="t", user_id="u", request_id="r", scope="mcp:knowledge"
        )
        assert "role" not in InternalToken.verify(plain, secret="s")

    def test_internal_token_rejects_wrong_scope(self) -> None:
        token = InternalToken.issue(
            secret="s", tenant_id="t", user_id="u", request_id="r", scope="runtime:run"
        )
        with pytest.raises(jwt.InvalidTokenError):
            InternalToken.verify(token, secret="s", required_scope="other")

    def test_session_event_stream_key(self) -> None:
        assert SessionEventStream.key("abc") == "session:abc:events"

    def test_redacting_filter_masks_credentials_and_personal_data(self) -> None:
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg=(
                "login password=hunter2 Authorization: Bearer tok.abc.def "
                "email=alice@example.com phone=13800138000"
            ),
            args=(),
            exc_info=None,
        )
        assert RedactingFilter().filter(record) is True
        message = record.getMessage()
        assert "hunter2" not in message
        assert "tok.abc.def" not in message
        assert "alice@example.com" not in message
        assert "13800138000" not in message
        assert "password=[REDACTED]" in message
        assert "a***@example.com" in message
        assert "138****8000" in message

    def test_redacting_filter_keeps_plain_messages(self) -> None:
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="request request_id=abc status=200 token_usage=12",
            args=(),
            exc_info=None,
        )
        RedactingFilter().filter(record)
        assert record.getMessage() == "request request_id=abc status=200 token_usage=12"

    def test_session_event_stream_registry_key(self) -> None:
        assert SessionEventStream.registry_key() == "session:events:streams"

    def test_session_event_stream_durable_stream_keys(self) -> None:
        assert SessionEventStream.durable_key("abc") == "session:abc:events:durable"
        assert SessionEventStream.durable_registry_key() == "session:events:durable:streams"

    def test_redact_value_matches_whole_sensitive_keys_not_substrings(self) -> None:
        payload = {
            "token_usage": {"prompt_tokens": 12, "completion_tokens": 4},
            "password": "hunter2",
            "token": "abc",
            "access_token": "xyz",
            "client_secret": "s3cr3t",
            "api_key": "key-123",
            "set-cookie": "sid=abc",
            "credentials": {"user": "bob"},
            "user": "alice",
            "nested": [{"refresh_token": "r1", "max_tokens": 50}],
        }

        redacted = RedactingFilter.redact_value(payload)

        assert redacted == {
            "token_usage": {"prompt_tokens": 12, "completion_tokens": 4},
            "password": "[REDACTED]",
            "token": "[REDACTED]",
            "access_token": "[REDACTED]",
            "client_secret": "[REDACTED]",
            "api_key": "[REDACTED]",
            "set-cookie": "[REDACTED]",
            "credentials": "[REDACTED]",
            "user": "alice",
            "nested": [{"refresh_token": "[REDACTED]", "max_tokens": 50}],
        }

    def test_redacting_filter_preserves_token_usage_extra_field(self) -> None:
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="llm call finished",
            args=(),
            exc_info=None,
        )
        record.token_usage = {"prompt_tokens": 12, "completion_tokens": 4}
        record.secret_key = "topsecret"

        RedactingFilter().filter(record)

        assert record.token_usage == {"prompt_tokens": 12, "completion_tokens": 4}
        assert record.secret_key == "[REDACTED]"
