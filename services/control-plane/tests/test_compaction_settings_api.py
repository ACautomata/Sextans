from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from adapter.db.identity.models import User as UserRow
from django.conf import settings
from django.test import Client
from sextans.common import InternalToken
from testsupport.rbac_fixtures import tenants, users

WORKBENCH_URL = "/api/compaction-settings"
INTERNAL_SCOPE = "runtime:compaction-settings"
DEFAULT_SETTINGS = {
    "trigger_fraction": 0.70,
    "tail_fraction": 0.20,
    "default_trigger_fraction": 0.70,
    "default_tail_fraction": 0.20,
    "input_budget_tokens": 24000,
    "output_reserve_tokens": 8000,
    "context_window_tokens": 32000,
    "updated_at": None,
}


@pytest.mark.django_db(databases=["default", "session"])
class TestCompactionSettingsApi:
    def signed_in(self, user: UserRow) -> Client:
        client = Client()
        users.login(client, user)
        return client

    def put(self, client: Client, payload: Any):
        return client.put(
            WORKBENCH_URL, data=json.dumps(payload), content_type="application/json"
        )

    def internal_token(
        self, *, user: UserRow, tenant_id: Any = None, scope: str = INTERNAL_SCOPE
    ) -> str:
        return InternalToken.issue(
            secret=settings.INTERNAL_JWT_SECRET,
            tenant_id=str(tenant_id or user.tenant_id),
            user_id=str(user.id),
            request_id=f"run-{uuid4().hex[:8]}",
            scope=scope,
        )

    def internal_url(self, user: UserRow) -> str:
        return f"/internal/users/{user.id}/compaction-settings"

    def internal_get(self, url: str, token: str | None):
        client = Client()
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token is not None else {}
        return client.get(url, **headers)

    def test_never_saved_user_reads_defaults_with_read_only_budget(self) -> None:
        user = users.create(tenant=tenants.create())
        response = self.signed_in(user).get(WORKBENCH_URL)

        assert response.status_code == 200
        assert response.json()["compaction_settings"] == DEFAULT_SETTINGS

    def test_saved_settings_are_persisted_and_reread(self) -> None:
        user = users.create(tenant=tenants.create())
        client = self.signed_in(user)

        saved = self.put(client, {"trigger_fraction": 0.55, "tail_fraction": 0.15})

        assert saved.status_code == 200
        payload = saved.json()["compaction_settings"]
        assert payload["trigger_fraction"] == 0.55
        assert payload["tail_fraction"] == 0.15
        assert payload["updated_at"] is not None
        assert payload["input_budget_tokens"] == 24000
        assert payload["context_window_tokens"] == 32000
        reread = client.get(WORKBENCH_URL).json()["compaction_settings"]
        assert reread == payload

        replaced = self.put(client, {"trigger_fraction": 0.90, "tail_fraction": 0.35})
        assert replaced.status_code == 200
        assert replaced.json()["compaction_settings"]["trigger_fraction"] == 0.90
        assert replaced.json()["compaction_settings"]["tail_fraction"] == 0.35
        assert client.get(WORKBENCH_URL).json()["compaction_settings"] == (
            replaced.json()["compaction_settings"]
        )

    def test_one_setting_covers_every_research_task_of_the_user(self) -> None:
        user = users.create(tenant=tenants.create())
        client = self.signed_in(user)
        first = client.post("/api/sessions", {"title": "任务一"}, content_type="application/json")
        second = client.post("/api/sessions", {"title": "任务二"}, content_type="application/json")
        assert first.status_code == 201 and second.status_code == 201
        self.put(client, {"trigger_fraction": 0.60, "tail_fraction": 0.25})

        assert client.get(WORKBENCH_URL).json()["compaction_settings"]["trigger_fraction"] == 0.60
        assert client.get(WORKBENCH_URL).json()["compaction_settings"]["tail_fraction"] == 0.25

    @pytest.mark.parametrize(
        ("payload", "reason"),
        [
            ({"trigger_fraction": "0.7", "tail_fraction": 0.2}, "压缩阈值必须是数值"),
            ({"trigger_fraction": 0.7, "tail_fraction": "0.2"}, "保留比例必须是数值"),
            ({"trigger_fraction": None, "tail_fraction": 0.2}, "压缩阈值必须是数值"),
            ({"trigger_fraction": True, "tail_fraction": 0.2}, "压缩阈值必须是数值"),
            ({"trigger_fraction": 0, "tail_fraction": 0.2}, "压缩阈值必须大于 0"),
            ({"trigger_fraction": -0.5, "tail_fraction": 0.2}, "压缩阈值必须大于 0"),
            ({"trigger_fraction": 1.1, "tail_fraction": 0.2}, "压缩阈值必须不超过 1"),
            ({"trigger_fraction": 0.7, "tail_fraction": 0}, "保留比例必须大于 0"),
            ({"trigger_fraction": 0.7, "tail_fraction": -0.1}, "保留比例必须大于 0"),
            ({"trigger_fraction": 0.7, "tail_fraction": 0.7}, "保留比例必须小于压缩阈值"),
            ({"trigger_fraction": 0.7, "tail_fraction": 0.9}, "保留比例必须小于压缩阈值"),
            ({"tail_fraction": 0.2}, "压缩阈值必须是数值"),
            ({"trigger_fraction": 0.7}, "保留比例必须是数值"),
        ],
    )
    def test_invalid_values_are_rejected_with_chinese_reason(
        self, payload: dict, reason: str
    ) -> None:
        user = users.create(tenant=tenants.create())
        client = self.signed_in(user)

        response = self.put(client, payload)

        assert response.status_code == 400
        body = response.json()
        assert body["code"] == "INVALID_INPUT"
        assert body["message"] == reason
        assert client.get(WORKBENCH_URL).json()["compaction_settings"] == DEFAULT_SETTINGS

    def test_rejected_save_keeps_the_previously_persisted_setting(self) -> None:
        user = users.create(tenant=tenants.create())
        client = self.signed_in(user)
        self.put(client, {"trigger_fraction": 0.55, "tail_fraction": 0.15})

        rejected = self.put(client, {"trigger_fraction": 0.40, "tail_fraction": 0.40})

        assert rejected.status_code == 400
        assert rejected.json()["message"] == "保留比例必须小于压缩阈值"
        stored = client.get(WORKBENCH_URL).json()["compaction_settings"]
        assert stored["trigger_fraction"] == 0.55
        assert stored["tail_fraction"] == 0.15

    @pytest.mark.parametrize(
        ("payload", "reason"),
        [
            (
                {"trigger_fraction": 0.8, "tail_fraction": 0.2, "input_budget_tokens": 999},
                "输入预算为只读，不可修改",
            ),
            (
                {"trigger_fraction": 0.8, "tail_fraction": 0.2, "context_window_tokens": 999},
                "上下文窗口为只读，不可修改",
            ),
            (
                {"trigger_fraction": 0.8, "tail_fraction": 0.2, "output_reserve_tokens": 999},
                "输出预留为只读，不可修改",
            ),
            (
                {"trigger_fraction": 0.8, "tail_fraction": 0.2, "compaction_enabled": True},
                "只支持修改压缩阈值与保留比例",
            ),
        ],
    )
    def test_read_only_and_unknown_fields_are_rejected(
        self, payload: dict, reason: str
    ) -> None:
        user = users.create(tenant=tenants.create())
        client = self.signed_in(user)

        response = self.put(client, payload)

        assert response.status_code == 400
        assert response.json()["message"] == reason
        stored = client.get(WORKBENCH_URL).json()["compaction_settings"]
        assert stored == DEFAULT_SETTINGS

    def test_read_only_budget_stays_system_configured_after_a_save(self) -> None:
        user = users.create(tenant=tenants.create())
        client = self.signed_in(user)

        saved = self.put(client, {"trigger_fraction": 0.95, "tail_fraction": 0.45})

        payload = saved.json()["compaction_settings"]
        assert payload["input_budget_tokens"] == 24000
        assert payload["output_reserve_tokens"] == 8000
        assert payload["context_window_tokens"] == 32000
        assert payload["input_budget_tokens"] == (
            payload["context_window_tokens"] - payload["output_reserve_tokens"]
        )

    def test_users_in_the_same_tenant_keep_independent_settings(self) -> None:
        tenant = tenants.create()
        first = users.create(tenant=tenant)
        second = users.create(tenant=tenant)
        first_client = self.signed_in(first)
        second_client = self.signed_in(second)

        self.put(first_client, {"trigger_fraction": 0.50, "tail_fraction": 0.10})

        assert second_client.get(WORKBENCH_URL).json()["compaction_settings"] == DEFAULT_SETTINGS
        self.put(second_client, {"trigger_fraction": 0.80, "tail_fraction": 0.30})

        first_read = first_client.get(WORKBENCH_URL).json()["compaction_settings"]
        second_read = second_client.get(WORKBENCH_URL).json()["compaction_settings"]
        assert (first_read["trigger_fraction"], first_read["tail_fraction"]) == (0.50, 0.10)
        assert (second_read["trigger_fraction"], second_read["tail_fraction"]) == (0.80, 0.30)

    def test_users_in_other_tenants_read_defaults(self) -> None:
        saved_user = users.create(tenant=tenants.create())
        outsider = users.create(tenant=tenants.create())
        self.put(self.signed_in(saved_user), {"trigger_fraction": 0.50, "tail_fraction": 0.10})

        response = self.signed_in(outsider).get(WORKBENCH_URL)

        assert response.json()["compaction_settings"] == DEFAULT_SETTINGS

    def test_anonymous_workbench_request_is_unauthenticated(self) -> None:
        response = Client().get(WORKBENCH_URL)
        assert response.status_code == 401

    def test_runtime_reads_the_same_stored_setting_with_an_internal_token(self) -> None:
        user = users.create(tenant=tenants.create())
        self.put(
            self.signed_in(user), {"trigger_fraction": 0.65, "tail_fraction": 0.25}
        )

        response = self.internal_get(self.internal_url(user), self.internal_token(user=user))

        assert response.status_code == 200
        payload = response.json()["compaction_settings"]
        assert payload["trigger_fraction"] == 0.65
        assert payload["tail_fraction"] == 0.25
        assert payload["input_budget_tokens"] == 24000
        assert payload["context_window_tokens"] == 32000

    def test_runtime_reads_defaults_when_the_user_never_saved(self) -> None:
        user = users.create(tenant=tenants.create())

        response = self.internal_get(self.internal_url(user), self.internal_token(user=user))

        assert response.status_code == 200
        assert response.json()["compaction_settings"] == DEFAULT_SETTINGS

    def test_runtime_read_requires_an_internal_token_with_the_compaction_scope(self) -> None:
        user = users.create(tenant=tenants.create())
        url = self.internal_url(user)

        assert self.internal_get(url, None).status_code == 401
        assert self.internal_get(url, "not-a-jwt").status_code == 401
        wrong_scope = self.internal_token(user=user, scope="runtime:goal-budget")
        assert self.internal_get(url, wrong_scope).status_code == 401

    def test_runtime_read_token_cannot_read_another_user(self) -> None:
        tenant = tenants.create()
        target = users.create(tenant=tenant)
        other = users.create(tenant=tenant)

        response = self.internal_get(
            self.internal_url(target), self.internal_token(user=other)
        )

        assert response.status_code == 403

    def test_runtime_read_token_cannot_cross_tenants(self) -> None:
        target = users.create(tenant=tenants.create())

        response = self.internal_get(
            self.internal_url(target),
            self.internal_token(user=target, tenant_id=uuid4()),
        )

        assert response.status_code == 403
