import jwt
import pytest
from sextans_common import InternalToken, SessionEventStream, Uuid7


def test_uuid7_is_version_7_and_unique() -> None:
    ids = [Uuid7.new() for _ in range(100)]
    assert all(i.version == 7 for i in ids)
    assert len(set(ids)) == 100


def test_internal_token_roundtrip() -> None:
    token = InternalToken.issue(
        secret="s", tenant_id="t", user_id="u", request_id="r", scope="runtime:run"
    )
    payload = InternalToken.verify(token, secret="s", required_scope="runtime:run")
    assert payload["tenant_id"] == "t"
    assert payload["scope"] == "runtime:run"


def test_internal_token_rejects_wrong_scope() -> None:
    token = InternalToken.issue(
        secret="s", tenant_id="t", user_id="u", request_id="r", scope="runtime:run"
    )
    with pytest.raises(jwt.InvalidTokenError):
        InternalToken.verify(token, secret="s", required_scope="other")


def test_session_event_stream_key() -> None:
    assert SessionEventStream.key("abc") == "session:abc:events"
