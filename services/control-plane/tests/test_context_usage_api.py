from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import pytest
from adapter.db.identity.models import User as UserRow
from adapter.db.session.models import Session
from adapter.events.redis_stream import RedisEventStreamReader
from django.conf import settings
from django.test import Client
from sextans.common import InternalToken
from sextans.contracts import SSEEvent
from testsupport.rbac_fixtures import tenants, users

INTERNAL_SCOPE = "runtime:context-usage"


@pytest.mark.django_db(databases=["default", "session"])
class TestContextUsageApi:
    def signed_in(self, user: UserRow) -> Client:
        client = Client()
        users.login(client, user)
        return client

    def create_session(self, user: UserRow) -> str:
        response = self.signed_in(user).post(
            "/api/sessions", {"title": "任务"}, content_type="application/json"
        )
        assert response.status_code == 201
        return response.json()["session"]["id"]

    def internal_url(self, session_id: str) -> str:
        return f"/internal/research-tasks/{session_id}/context-usage"

    def internal_token(
        self,
        *,
        user: UserRow,
        session_id: str,
        tenant_id: Any = None,
        scope: str = INTERNAL_SCOPE,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
    ) -> str:
        return InternalToken.issue(
            secret=settings.INTERNAL_JWT_SECRET,
            tenant_id=str(tenant_id or user.tenant_id),
            user_id=str(user.id),
            request_id=f"run-{uuid4().hex[:8]}",
            scope=scope,
            session_id=session_id,
            actor_kind=actor_kind,
            actor_id=actor_id,
        )

    def post_usage(self, session_id: str, token: str | None, payload: Any):
        client = Client()
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token is not None else {}
        return client.post(
            self.internal_url(session_id),
            data=payload,
            content_type="application/json",
            **headers,
        )

    def save_setting(self, user: UserRow, trigger: float, tail: float) -> None:
        client = self.signed_in(user)
        response = client.put(
            "/api/compaction-settings",
            data={"trigger_fraction": trigger, "tail_fraction": tail},
            content_type="application/json",
        )
        assert response.status_code == 200

    def published_events(self, session_id: str, event_type: str) -> list[SSEEvent]:
        async def collect() -> list[SSEEvent]:
            reader = RedisEventStreamReader()
            stream = reader.read_after(session_id, "0-0", block_ms=50)
            events: list[SSEEvent] = []
            try:
                while True:
                    frame = await asyncio.wait_for(anext(stream), timeout=1.0)
                    if frame is None:
                        break
                    if frame[1].type == event_type:
                        events.append(frame[1])
            finally:
                await stream.aclose()
            return events

        return asyncio.run(collect())

    def test_reports_context_usage_and_pushes_a_replayable_sse_event(self) -> None:
        user = users.create(tenant=tenants.create())
        session_id = self.create_session(user)
        token = self.internal_token(user=user, session_id=session_id)

        response = self.post_usage(
            session_id, token, {"tokens": 12345, "input_budget_tokens": 24000}
        )

        assert response.status_code == 202
        events = self.published_events(session_id, "context.usage.updated")
        assert len(events) == 1
        event = events[0]
        assert event.session_id == session_id
        assert event.data == {
            "tokens": 12345,
            "input_budget_tokens": 24000,
            "trigger_fraction": 0.70,
            "tail_fraction": 0.20,
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        assert not any("memory" in key or "l0" in key for key in event.data)

    def test_event_carries_the_users_saved_compaction_fractions(self) -> None:
        user = users.create(tenant=tenants.create())
        session_id = self.create_session(user)
        self.save_setting(user, trigger=0.55, tail=0.15)
        token = self.internal_token(user=user, session_id=session_id)

        response = self.post_usage(
            session_id, token, {"tokens": 9000, "input_budget_tokens": 24000}
        )

        assert response.status_code == 202
        event = self.published_events(session_id, "context.usage.updated")[0]
        assert event.data["trigger_fraction"] == 0.55
        assert event.data["tail_fraction"] == 0.15

    def test_each_report_is_appended_to_the_session_replay_stream(self) -> None:
        user = users.create(tenant=tenants.create())
        session_id = self.create_session(user)
        token = self.internal_token(user=user, session_id=session_id)

        self.post_usage(session_id, token, {"tokens": 1000, "input_budget_tokens": 24000})
        self.post_usage(session_id, token, {"tokens": 2000, "input_budget_tokens": 24000})

        events = self.published_events(session_id, "context.usage.updated")
        assert [event.data["tokens"] for event in events] == [1000, 2000]

    def test_teammate_usage_is_published_with_its_actor_identity(self) -> None:
        user = users.create(tenant=tenants.create())
        session_id = self.create_session(user)
        teammate_id = str(uuid4())
        token = self.internal_token(
            user=user,
            session_id=session_id,
            actor_kind="teammate",
            actor_id=f"teammate:{teammate_id}",
        )

        response = self.post_usage(
            session_id, token, {"tokens": 4000, "input_budget_tokens": 24000}
        )

        assert response.status_code == 202
        event = self.published_events(session_id, "context.usage.updated")[0]
        assert event.data["actor_kind"] == "teammate"
        assert event.data["actor_id"] == f"teammate:{teammate_id}"

    @pytest.mark.parametrize(
        ("payload", "status"),
        [
            ({}, 400),
            ({"tokens": -1, "input_budget_tokens": 24000}, 400),
            ({"tokens": "many", "input_budget_tokens": 24000}, 400),
            ({"tokens": 100, "input_budget_tokens": 0}, 400),
            ({"tokens": 100}, 400),
            ({"tokens": 100, "input_budget_tokens": 24000, "memory_l0_tokens": 2000}, 400),
        ],
    )
    def test_invalid_usage_payloads_are_rejected(self, payload: dict, status: int) -> None:
        user = users.create(tenant=tenants.create())
        session_id = self.create_session(user)
        token = self.internal_token(user=user, session_id=session_id)

        response = self.post_usage(session_id, token, payload)

        assert response.status_code == status
        assert self.published_events(session_id, "context.usage.updated") == []

    def test_report_requires_an_internal_token_with_the_context_usage_scope(self) -> None:
        user = users.create(tenant=tenants.create())
        session_id = self.create_session(user)
        payload = {"tokens": 100, "input_budget_tokens": 24000}

        assert self.post_usage(session_id, None, payload).status_code == 401
        assert self.post_usage(session_id, "not-a-jwt", payload).status_code == 401
        wrong_scope = self.internal_token(
            user=user, session_id=session_id, scope="runtime:compaction-settings"
        )
        assert self.post_usage(session_id, wrong_scope, payload).status_code == 401

    def test_report_token_cannot_report_for_another_task(self) -> None:
        user = users.create(tenant=tenants.create())
        session_id = self.create_session(user)
        other_session_id = self.create_session(user)
        token = self.internal_token(user=user, session_id=other_session_id)

        response = self.post_usage(
            session_id, token, {"tokens": 100, "input_budget_tokens": 24000}
        )

        assert response.status_code == 403
        assert self.published_events(session_id, "context.usage.updated") == []

    def test_report_token_cannot_report_for_another_users_task(self) -> None:
        tenant = tenants.create()
        owner = users.create(tenant=tenant)
        outsider = users.create(tenant=tenant)
        session_id = self.create_session(owner)
        token = self.internal_token(user=outsider, session_id=session_id)

        response = self.post_usage(
            session_id, token, {"tokens": 100, "input_budget_tokens": 24000}
        )

        assert response.status_code == 403
        assert self.published_events(session_id, "context.usage.updated") == []

    def test_report_for_an_unknown_task_is_forbidden(self) -> None:
        user = users.create(tenant=tenants.create())
        session_id = str(uuid4())
        token = self.internal_token(user=user, session_id=session_id)

        response = self.post_usage(
            session_id, token, {"tokens": 100, "input_budget_tokens": 24000}
        )

        assert response.status_code == 403
        assert Session.objects.using("session").filter(pk=session_id).count() == 0
