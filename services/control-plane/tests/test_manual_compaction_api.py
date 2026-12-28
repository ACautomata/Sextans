from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.runtime.client import HttpAgentRuntimeGateway, RuntimeUnavailable
from application.session.model import (
    InvalidSessionInput,
    Session,
    SessionBusy,
    SessionForbidden,
    SessionNotFound,
)
from django.test import Client
from sextans.common import InternalToken
from sextans.contracts import ManualCompactRequest, ManualCompactResponse

TENANT_ID = UUID("0190f200-0000-7000-8000-000000000001")
SESSION_ID = UUID("0190f200-0000-7000-8000-000000000002")
USER_ID = UUID("0190f200-0000-7000-8000-000000000003")
SECRET = "s" * 32


class CompactStubClient:
    def __init__(self, response: httpx.Response | None = None, error: Exception | None = None):
        self.response = response
        self.error = error
        self.calls: list[dict] = []

    def post(self, url, *, json=None, headers=None, timeout=None) -> httpx.Response:
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response


class TestManualCompactionRuntimeClient:
    def make_request(self) -> ManualCompactRequest:
        return ManualCompactRequest(
            session_id=SESSION_ID,
            tenant_id=TENANT_ID,
            user_id=USER_ID,
            request_id="req-manual-1",
            focus="保留配方沸点约束",
            teammate_id=UUID("0190f200-0000-7000-8000-000000000099"),
        )

    def make_response(self, status_code: int, body: dict | None = None) -> httpx.Response:
        return httpx.Response(
            status_code,
            json=body if body is not None else {},
            request=httpx.Request("POST", "http://runtime/internal/sessions/x/compact"),
        )

    def make_success_body(self) -> dict:
        return ManualCompactResponse(
            compacted=True,
            projection_id=uuid4(),
            content_hash="a" * 64,
            from_seq=0,
            to_seq=9,
            tail_start_message_id="msg-9",
            focus="保留配方沸点约束",
            thread_id="teammate:0190f200-0000-7000-8000-000000000099",
            actor_kind="main_assistant",
            actor_id="main",
            algorithm_version="v2",
        ).model_dump(mode="json")

    def make_gateway(self, client: CompactStubClient) -> HttpAgentRuntimeGateway:
        return HttpAgentRuntimeGateway(base_url="http://runtime", secret=SECRET, client=client)

    def test_compact_posts_manual_scope_token_and_parses_response(self) -> None:
        body = self.make_success_body()
        client = CompactStubClient(self.make_response(200, body))
        gateway = self.make_gateway(client)
        result = gateway.compact(self.make_request())
        assert isinstance(result, ManualCompactResponse)
        assert result.compacted is True
        assert result.content_hash == body["content_hash"]
        assert result.focus == "保留配方沸点约束"
        assert result.trigger_source == "manual"
        assert len(client.calls) == 1
        call = client.calls[0]
        assert call["url"] == f"http://runtime/internal/sessions/{SESSION_ID}/compact"
        assert call["json"]["session_id"] == str(SESSION_ID)
        assert call["json"]["tenant_id"] == str(TENANT_ID)
        assert call["json"]["user_id"] == str(USER_ID)
        assert call["json"]["request_id"] == "req-manual-1"
        assert call["json"]["focus"] == "保留配方沸点约束"
        assert call["json"]["teammate_id"] == "0190f200-0000-7000-8000-000000000099"
        assert call["headers"]["X-Request-ID"] == "req-manual-1"
        token = call["headers"]["Authorization"].removeprefix("Bearer ")
        claims = InternalToken.verify(token, secret=SECRET, required_scope="runtime:compact")
        assert claims["tenant_id"] == str(TENANT_ID)
        assert claims["session_id"] == str(SESSION_ID)

    def test_compact_maps_client_and_server_errors_to_domain_errors(self) -> None:
        invalid = self.make_gateway(
            CompactStubClient(self.make_response(400, {"detail": "session_id mismatch"}))
        )
        with pytest.raises(InvalidSessionInput):
            invalid.compact(self.make_request())

        forbidden = self.make_gateway(
            CompactStubClient(self.make_response(403, {"detail": "tenant mismatch"}))
        )
        with pytest.raises(SessionForbidden):
            forbidden.compact(self.make_request())

        missing = self.make_gateway(
            CompactStubClient(self.make_response(404, {"detail": "session not found"}))
        )
        with pytest.raises(SessionNotFound):
            missing.compact(self.make_request())

        busy = self.make_gateway(
            CompactStubClient(self.make_response(409, {"detail": "conflict"}))
        )
        with pytest.raises(SessionBusy):
            busy.compact(self.make_request())

        unavailable = self.make_gateway(
            CompactStubClient(self.make_response(503, {"detail": "runtime not ready"}))
        )
        with pytest.raises(RuntimeUnavailable):
            unavailable.compact(self.make_request())

        offline = self.make_gateway(CompactStubClient(error=httpx.ConnectError("down")))
        with pytest.raises(RuntimeUnavailable):
            offline.compact(self.make_request())

        malformed = self.make_gateway(CompactStubClient(self.make_response(200, {"bad": 1})))
        with pytest.raises(RuntimeUnavailable):
            malformed.compact(self.make_request())


class TestManualCompactionApi:
    def create_tenant(self) -> TenantRow:
        return TenantRow.objects.using("default").create(
            name="压缩测试租户", slug=f"compact-{uuid4().hex[:8]}"
        )

    def create_user(self, role: str = "member", tenant: TenantRow | None = None) -> UserRow:
        tenant = tenant or self.create_tenant()
        return UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"compact-user-{uuid4().hex[:8]}",
            role=role,
            email=f"{uuid4().hex[:6]}@example.com",
            password_hash="not-a-real-hash",
        )

    def login_client(self, client: Client, user: UserRow) -> None:
        session = client.session
        session["user_id"] = str(user.id)
        session.save()

    def create_session_row(self, user: UserRow, status: str = "active") -> Session:
        session = Session.create(
            tenant_id=user.tenant_id,
            user_id=user.id,
            title="手动压缩会话",
            now=datetime.now(UTC),
        )
        if status != "active":
            session = Session(**{**session.__dict__, "status": status})
        DjangoSessionRepository().add(session)
        return session

    def url_for(self, session_id: UUID) -> str:
        return f"/api/sessions/{session_id}/compact"

    def post_json(self, client: Client, url: str, payload: dict, **extra):
        return client.post(url, data=json.dumps(payload), content_type="application/json", **extra)

    def runtime_ok(
        self, focus: str | None = None, thread_id: str = "main"
    ) -> ManualCompactResponse:
        return ManualCompactResponse(
            compacted=True,
            projection_id=uuid4(),
            content_hash="b" * 64,
            from_seq=0,
            to_seq=11,
            tail_start_message_id="m12",
            focus=focus,
            thread_id=thread_id,
            actor_kind="main_assistant",
            actor_id="main",
            algorithm_version="v2",
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_unauthenticated_cannot_compact_and_never_calls_runtime(self) -> None:
        member = self.create_user("member")
        session = self.create_session_row(member)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            response = self.post_json(Client(), self.url_for(session.id), {})
            assert response.status_code == 401
            assert response.json()["code"] == "UNAUTHENTICATED"
            gateway.return_value.compact.assert_not_called()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_owner_triggers_manual_compaction_forwarding_focus_and_teammate(self) -> None:
        member = self.create_user("member")
        session = self.create_session_row(member)
        teammate_id = uuid4()
        client = Client()
        self.login_client(client, member)
        thread_id = f"teammate:{teammate_id}"
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            gateway.return_value.compact.return_value = self.runtime_ok(
                focus="保留沸点约束", thread_id=thread_id
            )
            response = self.post_json(
                client,
                self.url_for(session.id),
                {"focus": "保留沸点约束", "teammate_id": str(teammate_id)},
            )
            assert response.status_code == 200, response.content
            body = response.json()
            assert body["compacted"] is True
            assert body["trigger_source"] == "manual"
            assert body["focus"] == "保留沸点约束"
            assert body["thread_id"] == thread_id
            assert body["to_seq"] == 11
            assert body["fallback_view"] is None
            sent = gateway.return_value.compact.call_args.args[0]
            assert isinstance(sent, ManualCompactRequest)
            assert sent.session_id == session.id
            assert sent.tenant_id == member.tenant_id
            assert sent.user_id == member.id
            assert sent.focus == "保留沸点约束"
            assert sent.teammate_id == teammate_id
            assert 1 <= len(sent.request_id) <= 128

    @pytest.mark.django_db(databases=["default", "session"])
    def test_default_target_is_main_session_thread(self) -> None:
        member = self.create_user("member")
        session = self.create_session_row(member)
        client = Client()
        self.login_client(client, member)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            gateway.return_value.compact.return_value = self.runtime_ok(
                thread_id=str(session.id)
            )
            response = self.post_json(client, self.url_for(session.id), {})
            assert response.status_code == 200, response.content
            assert response.json()["thread_id"] == str(session.id)
            sent = gateway.return_value.compact.call_args.args[0]
            assert sent.teammate_id is None
            assert sent.focus is None
            assert sent.target_thread_id == str(session.id)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_non_owner_viewer_cross_tenant_missing_and_archived_are_rejected(self) -> None:
        tenant = self.create_tenant()
        owner = self.create_user("member", tenant)
        peer = self.create_user("member", tenant)
        viewer = self.create_user("viewer", tenant)
        outsider = self.create_user("member")
        own_session = self.create_session_row(owner)
        outsider_session = self.create_session_row(outsider)
        archived_session = self.create_session_row(owner, status="archived")

        peer_client = Client()
        self.login_client(peer_client, peer)
        viewer_client = Client()
        self.login_client(viewer_client, viewer)
        owner_client = Client()
        self.login_client(owner_client, owner)

        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            peer_denied = self.post_json(peer_client, self.url_for(own_session.id), {})
            assert peer_denied.status_code == 403
            viewer_denied = self.post_json(viewer_client, self.url_for(own_session.id), {})
            assert viewer_denied.status_code == 403
            cross_tenant = self.post_json(
                owner_client, self.url_for(outsider_session.id), {}
            )
            assert cross_tenant.status_code == 404
            missing = self.post_json(owner_client, self.url_for(uuid4()), {})
            assert missing.status_code == 404
            archived = self.post_json(owner_client, self.url_for(archived_session.id), {})
            assert archived.status_code == 409
            gateway.return_value.compact.assert_not_called()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_invalid_focus_length_rejected_before_runtime(self) -> None:
        member = self.create_user("member")
        session = self.create_session_row(member)
        client = Client()
        self.login_client(client, member)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            response = self.post_json(
                client, self.url_for(session.id), {"focus": "x" * 2001}
            )
            assert response.status_code == 400
            gateway.return_value.compact.assert_not_called()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_csrf_required_and_valid_csrf_accepted(self) -> None:
        member = self.create_user("member")
        session = self.create_session_row(member)
        client = Client(enforce_csrf_checks=True)
        self.login_client(client, member)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            gateway.return_value.compact.return_value = self.runtime_ok()
            denied = self.post_json(client, self.url_for(session.id), {})
            assert denied.status_code == 403
            gateway.return_value.compact.assert_not_called()

            token = "c" * 32
            client.cookies["csrftoken"] = token
            accepted = self.post_json(
                client,
                self.url_for(session.id),
                {},
                HTTP_X_CSRFTOKEN=token,
            )
            assert accepted.status_code == 200, accepted.content
            gateway.return_value.compact.assert_called_once()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_runtime_not_found_and_unavailable_errors_mapped(self) -> None:
        member = self.create_user("member")
        session = self.create_session_row(member)
        client = Client()
        self.login_client(client, member)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            gateway.return_value.compact.side_effect = SessionNotFound("missing")
            not_found = self.post_json(client, self.url_for(session.id), {})
            assert not_found.status_code == 404
            assert not_found.json()["code"] == "NOT_FOUND"

            gateway.return_value.compact.side_effect = RuntimeUnavailable("down")
            unavailable = self.post_json(client, self.url_for(session.id), {})
            assert unavailable.status_code == 502
            assert unavailable.json()["code"] == "UPSTREAM_UNAVAILABLE"
