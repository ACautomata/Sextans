from __future__ import annotations

import json
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.ratelimit.redis_window import RedisSlidingWindowLimiter
from application.identity.model import User
from application.ratelimit.model import RateLimitRule
from config.settings import TrustedProxyConfig
from django.test import Client, override_settings


class TestRateLimit:
    def create_user(self, role: str = "member", username: str | None = None) -> User:
        tenant = TenantRow.objects.using("default").create(
            name="demo", slug=f"demo-{uuid4().hex[:8]}"
        )
        row = UserRow.objects.using("default").create(
            tenant=tenant,
            username=username or f"user-{uuid4().hex[:8]}",
            role=role,
            password_hash="not-a-real-hash",
        )
        return User(
            id=row.id,
            tenant_id=tenant.id,
            username=row.username,
            role=row.role,
            password_hash=row.password_hash,
        )

    def login_client(self, client: Client, user: User) -> None:
        session = client.session
        session["user_id"] = str(user.id)
        session.save()

    def test_sliding_window_limiter_blocks_and_recovers(self, redis_client) -> None:
        limiter = RedisSlidingWindowLimiter(redis_client, prefix=f"test-window-{uuid4().hex}")
        rule = RateLimitRule(name="login", limit=3, window_seconds=60)
        start = 1_000_000.0
        decisions = [limiter.hit(rule, "10.0.0.1", now=start + i) for i in range(3)]
        assert all(d.allowed for d in decisions)
        assert [d.remaining for d in decisions] == [2, 1, 0]

        blocked = limiter.hit(rule, "10.0.0.1", now=start + 10)
        assert blocked.allowed is False
        assert 1 <= blocked.retry_after <= 60
        assert limiter.hit(rule, "10.0.0.2", now=start + 10).allowed is True

        recovered = limiter.hit(rule, "10.0.0.1", now=start + 61)
        assert recovered.allowed is True

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize("retry_after", [None, "12"])
    def test_runtime_capacity_is_not_a_user_rate_limit(self, retry_after) -> None:
        client = Client()
        self.login_client(client, self.create_user())
        created = client.post("/api/sessions", data="{}", content_type="application/json")
        session_id = created.json()["session"]["id"]
        response = httpx.Response(
            429,
            json={"detail": "too many concurrent runs"},
            headers={"Retry-After": retry_after} if retry_after else {},
        )
        with patch.object(httpx.Client, "post", return_value=response):
            result = client.post(
                f"/api/sessions/{session_id}/messages",
                data=json.dumps({"content": "继续研发任务"}),
                content_type="application/json",
            )
        assert result.status_code == 429
        assert result.json()["code"] == "RUNTIME_CAPACITY_EXCEEDED"
        assert result.get("Retry-After") == retry_after
        assert result.json()["request_id"]

    @pytest.mark.django_db(databases=["default", "session"])
    def test_login_rate_limit_is_five_per_minute_per_ip(self, redis_client) -> None:
        client = Client()
        payload = json.dumps({"username": "nobody", "password": "wrong"})
        for _ in range(5):
            response = client.post(
                "/api/auth/login",
                data=payload,
                content_type="application/json",
                REMOTE_ADDR="10.0.0.5",
            )
            assert response.status_code == 401

        blocked = client.post(
            "/api/auth/login", data=payload, content_type="application/json", REMOTE_ADDR="10.0.0.5"
        )
        assert blocked.status_code == 429
        assert int(blocked["Retry-After"]) >= 1
        assert blocked.json()["code"] == "RATE_LIMITED"

        other_ip = client.post(
            "/api/auth/login", data=payload, content_type="application/json", REMOTE_ADDR="10.0.0.6"
        )
        assert other_ip.status_code == 401

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(RATE_LIMIT_WRITE=(10, 60))
    def test_write_rate_limit_is_ten_per_minute_per_user(self, redis_client) -> None:
        user = self.create_user(role="member")
        client = Client()
        self.login_client(client, user)
        for index in range(10):
            response = client.post(
                "/api/sessions",
                data=json.dumps({"title": f"研发任务 {index}"}),
                content_type="application/json",
            )
            assert response.status_code == 201

        blocked = client.post(
            "/api/sessions",
            data=json.dumps({}),
            content_type="application/json",
        )
        assert blocked.status_code == 429
        assert int(blocked["Retry-After"]) >= 1
        assert blocked.json()["code"] == "RATE_LIMITED"

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(RATE_LIMIT_READ=(120, 60))
    def test_read_rate_limit_is_120_per_minute_per_user(self, redis_client) -> None:
        user = self.create_user(role="member")
        client = Client()
        self.login_client(client, user)
        for _ in range(120):
            response = client.get("/api/sessions")
            assert response.status_code == 200
        blocked = client.get("/api/sessions")
        assert blocked.status_code == 429
        assert int(blocked["Retry-After"]) >= 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_read_and_write_thresholds_are_configurable(self, redis_client) -> None:
        user = self.create_user(role="member")
        client = Client()
        self.login_client(client, user)
        with override_settings(RATE_LIMIT_WRITE=(2, 60), RATE_LIMIT_READ=(3, 60)):
            for index in range(2):
                response = client.post(
                    "/api/sessions",
                    data=json.dumps({"title": f"研发任务 {index}"}),
                    content_type="application/json",
                )
                assert response.status_code == 201
            blocked_write = client.post(
                "/api/sessions",
                data=json.dumps({}),
                content_type="application/json",
            )
            assert blocked_write.status_code == 429
            assert blocked_write.json()["code"] == "RATE_LIMITED"

            for _ in range(3):
                response = client.get("/api/sessions")
                assert response.status_code == 200
            blocked_read = client.get("/api/sessions")
            assert blocked_read.status_code == 429
            assert blocked_read.json()["code"] == "RATE_LIMITED"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_login_rate_limit_is_enforced_per_username_across_ips(self, redis_client) -> None:
        client = Client()
        payload = json.dumps({"username": "victim", "password": "wrong"})
        for index in range(10):
            response = client.post(
                "/api/auth/login",
                data=payload,
                content_type="application/json",
                REMOTE_ADDR=f"10.2.0.{index + 1}",
            )
            assert response.status_code == 401

        blocked = client.post(
            "/api/auth/login",
            data=json.dumps({"username": "VICTIM", "password": "wrong"}),
            content_type="application/json",
            REMOTE_ADDR="10.2.0.200",
        )
        assert blocked.status_code == 429
        assert blocked.json()["code"] == "RATE_LIMITED"
        assert int(blocked["Retry-After"]) >= 1

        other = client.post(
            "/api/auth/login",
            data=json.dumps({"username": "someone-else", "password": "wrong"}),
            content_type="application/json",
            REMOTE_ADDR="10.2.0.201",
        )
        assert other.status_code == 401

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(TRUSTED_PROXY_CONFIG=TrustedProxyConfig())
    def test_forged_forwarded_for_does_not_bypass_login_rate_limit(self, redis_client) -> None:
        client = Client()
        payload = json.dumps({"username": "nobody", "password": "wrong"})
        for index in range(5):
            response = client.post(
                "/api/auth/login",
                data=payload,
                content_type="application/json",
                REMOTE_ADDR="10.3.0.5",
                HTTP_X_FORWARDED_FOR=f"203.0.113.{index + 1}",
                HTTP_X_REAL_IP=f"203.0.113.{index + 1}",
            )
            assert response.status_code == 401

        blocked = client.post(
            "/api/auth/login",
            data=payload,
            content_type="application/json",
            REMOTE_ADDR="10.3.0.5",
            HTTP_X_FORWARDED_FOR="203.0.113.200",
            HTTP_X_REAL_IP="203.0.113.200",
        )
        assert blocked.status_code == 429
        assert blocked.json()["code"] == "RATE_LIMITED"

        other_source = client.post(
            "/api/auth/login",
            data=payload,
            content_type="application/json",
            REMOTE_ADDR="10.3.0.6",
            HTTP_X_FORWARDED_FOR="203.0.113.1",
            HTTP_X_REAL_IP="203.0.113.1",
        )
        assert other_source.status_code == 401

    @pytest.mark.django_db(databases=["default", "session"])
    def test_ipv4_mapped_ipv6_and_ipv4_share_login_rate_limit_key(self, redis_client) -> None:
        client = Client()
        payload = json.dumps({"username": "nobody", "password": "wrong"})
        with override_settings(TRUSTED_PROXY_CONFIG=TrustedProxyConfig(("172.28.0.2/32",))):
            for _ in range(5):
                response = client.post(
                    "/api/auth/login",
                    data=payload,
                    content_type="application/json",
                    REMOTE_ADDR="172.28.0.2",
                    HTTP_X_FORWARDED_FOR="::ffff:203.0.113.9",
                )
                assert response.status_code == 401
            blocked = client.post(
                "/api/auth/login",
                data=payload,
                content_type="application/json",
                REMOTE_ADDR="::ffff:172.28.0.2",
                HTTP_X_FORWARDED_FOR="203.0.113.9",
            )
            assert blocked.status_code == 429
            assert blocked.json()["code"] == "RATE_LIMITED"
            other_client = client.post(
                "/api/auth/login",
                data=payload,
                content_type="application/json",
                REMOTE_ADDR="172.28.0.2",
                HTTP_X_FORWARDED_FOR="203.0.113.10",
            )
            assert other_client.status_code == 401

    @pytest.mark.django_db(databases=["default", "session"])
    def test_external_lb_chain_rate_limits_by_verified_client_ip(self, redis_client) -> None:
        client = Client()
        payload = json.dumps({"username": "nobody", "password": "wrong"})
        config = TrustedProxyConfig(("172.28.0.2/32", "10.8.0.10/32"))
        with override_settings(TRUSTED_PROXY_CONFIG=config):
            for index in range(5):
                response = client.post(
                    "/api/auth/login",
                    data=payload,
                    content_type="application/json",
                    REMOTE_ADDR="172.28.0.2",
                    HTTP_X_FORWARDED_FOR=f"203.0.113.{index + 1}, 203.0.113.9, 10.8.0.10",
                )
                assert response.status_code == 401
            blocked = client.post(
                "/api/auth/login",
                data=payload,
                content_type="application/json",
                REMOTE_ADDR="172.28.0.2",
                HTTP_X_FORWARDED_FOR="203.0.113.200, 203.0.113.9, 10.8.0.10",
            )
            assert blocked.status_code == 429
            other_client = client.post(
                "/api/auth/login",
                data=payload,
                content_type="application/json",
                REMOTE_ADDR="172.28.0.2",
                HTTP_X_FORWARDED_FOR="203.0.113.200, 203.0.113.10, 10.8.0.10",
            )
            assert other_client.status_code == 401

    @pytest.mark.django_db(databases=["default", "session"])
    def test_untrusted_hop_prevents_forged_left_hop_from_escaping_login_limit(
        self, redis_client
    ) -> None:
        client = Client()
        payload = json.dumps({"username": "nobody", "password": "wrong"})
        config = TrustedProxyConfig(("172.28.0.2/32", "10.8.0.10/32"))
        with override_settings(TRUSTED_PROXY_CONFIG=config):
            for index in range(5):
                response = client.post(
                    "/api/auth/login",
                    data=payload,
                    content_type="application/json",
                    REMOTE_ADDR="172.28.0.2",
                    HTTP_X_FORWARDED_FOR=f"203.0.113.{index + 1}, 198.51.100.7, 10.8.0.10",
                )
                assert response.status_code == 401
            blocked = client.post(
                "/api/auth/login",
                data=payload,
                content_type="application/json",
                REMOTE_ADDR="172.28.0.2",
                HTTP_X_FORWARDED_FOR="203.0.113.200, 198.51.100.7, 10.8.0.10",
            )
            assert blocked.status_code == 429

    @pytest.mark.django_db(databases=["default", "session"])
    def test_trusted_proxy_rate_limits_by_real_client_ip(self, redis_client) -> None:
        client = Client()
        payload = json.dumps({"username": "nobody", "password": "wrong"})
        with override_settings(TRUSTED_PROXY_CONFIG=TrustedProxyConfig(("10.9.0.0/16",))):
            for _ in range(5):
                response = client.post(
                    "/api/auth/login",
                    data=payload,
                    content_type="application/json",
                    REMOTE_ADDR="10.9.0.5",
                    HTTP_X_FORWARDED_FOR="203.0.113.9",
                    HTTP_X_REAL_IP="203.0.113.9",
                )
                assert response.status_code == 401
            blocked = client.post(
                "/api/auth/login",
                data=payload,
                content_type="application/json",
                REMOTE_ADDR="10.9.0.5",
                HTTP_X_FORWARDED_FOR="203.0.113.9",
                HTTP_X_REAL_IP="203.0.113.9",
            )
            assert blocked.status_code == 429
            other_client = client.post(
                "/api/auth/login",
                data=payload,
                content_type="application/json",
                REMOTE_ADDR="10.9.0.5",
                HTTP_X_FORWARDED_FOR="203.0.113.10",
                HTTP_X_REAL_IP="203.0.113.10",
            )
            assert other_client.status_code == 401
