from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import pytest
from adapter.db.repositories import DjangoSessionRepository
from adapter.runtime.client import RuntimeUnavailable
from application.session.model import Session
from django.test import Client
from sextans.contracts import MemoryCardListOutput, MemoryCardView
from testsupport.rbac_fixtures import tenants, users


class TestMemoryCardsApi:
    def create_session_row(self, user):
        session = Session.create(
            tenant_id=user.tenant_id, user_id=user.id, title="记忆卡片测试", now=datetime.now(UTC)
        )
        DjangoSessionRepository().add(session)
        return session

    def card(self, session, *, key: str, pinned: bool) -> MemoryCardView:
        return MemoryCardView(
            card_id=uuid4(),
            tenant_id=session.tenant_id,
            session_id=session.id,
            key=key,
            version=1,
            kind="goal" if pinned else "note",
            value=f"{key} 摘要",
            refs=[uuid4()],
            tags=["核验"],
            pinned=pinned,
            state="active",
            author_user_id=session.user_id,
            actor_kind="main_assistant",
            actor_id="main",
            actor_role="member",
            content_sha256="a" * 64,
            created_at=datetime.now(UTC),
        )

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_control_plane_reads_memory_cards_from_runtime_with_session_rbac(self) -> None:
        tenant = tenants.create()
        owner = users.create("member", tenant)
        viewer = users.create("viewer", tenant)
        other_member = users.create("member", tenant)
        outsider = users.create("member")
        session = self.create_session_row(owner)
        cards = MemoryCardListOutput(
            session_id=session.id,
            cards=[
                self.card(session, key="goal/main", pinned=True),
                self.card(session, key="note/research", pinned=False),
            ],
        )
        client = Client()
        for user in (owner, viewer):
            users.login(client, user)
            with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
                gateway.return_value.list_cards.return_value = cards
                response = client.get(f"/api/sessions/{session.id}/memory-cards")
            assert response.status_code == 200, response.content
            body = response.json()
            assert body["ok"] is True
            assert body["session_id"] == str(session.id)
            assert [card["key"] for card in body["cards"]] == ["goal/main", "note/research"]
            assert [card["pinned"] for card in body["cards"]] == [True, False]
            assert body["cards"][0]["provenance"] == "agent_summary"
            assert body["cards"][0]["content_sha256"] == "a" * 64
            call = gateway.return_value.list_cards.call_args.kwargs
            assert call["tenant_id"] == session.tenant_id
            assert call["user_id"] == session.user_id
            assert call["session_id"] == session.id
            assert call["request_id"]

        users.login(client, other_member)
        assert client.get(f"/api/sessions/{session.id}/memory-cards").status_code == 403
        users.login(client, outsider)
        assert client.get(f"/api/sessions/{session.id}/memory-cards").status_code == 404

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_unreachable_runtime_maps_to_upstream_unavailable(self) -> None:
        tenant = tenants.create()
        owner = users.create("member", tenant)
        session = self.create_session_row(owner)
        client = Client()
        users.login(client, owner)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            gateway.return_value.list_cards.side_effect = RuntimeUnavailable("down")
            response = client.get(f"/api/sessions/{session.id}/memory-cards")
        assert response.status_code == 502
        assert response.json()["code"] == "UPSTREAM_UNAVAILABLE"

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_removed_legacy_memory_read_routes_are_gone(self) -> None:
        tenant = tenants.create()
        owner = users.create("member", tenant)
        session = self.create_session_row(owner)
        client = Client()
        users.login(client, owner)
        for path in (
            f"/api/sessions/{session.id}/hot-note",
            f"/api/sessions/{session.id}/hot-note/history",
            f"/api/sessions/{session.id}/memory-indexes",
        ):
            assert client.get(path).status_code == 404
