from __future__ import annotations

import contextlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoPasswordHasher, DjangoUserRepository
from application.identity.model import MAX_FAILED_LOGINS, InvalidCredentials
from application.identity.use_case import DUMMY_PASSWORD_HASH, AuthenticateUser
from argon2 import extract_parameters
from django.contrib.auth.hashers import (
    PBKDF2PasswordHasher,
    check_password,
    identify_hasher,
    make_password,
)
from django.db import IntegrityError, connections, transaction
from django.test import Client


class BarrierHasher:
    def __init__(self, barrier: Barrier) -> None:
        self._barrier = barrier

    def verify(self, raw_password: str, encoded: str) -> bool:
        self._barrier.wait(timeout=10)
        return False


class LockoutDuringVerifyHasher:
    """Locks the account through real DB writes while the password is verified."""

    def __init__(self, now: datetime) -> None:
        self._now = now
        self._locked = False

    def verify(self, raw_password: str, encoded: str) -> bool:
        if not self._locked:
            self._locked = True
            failing = AuthenticateUser(DjangoUserRepository(), self)
            for _ in range(5):
                with contextlib.suppress(InvalidCredentials):
                    failing.execute("demo", "wrong", self._now)
        return check_password(raw_password, encoded)


class RecordingHasher:
    """Password hasher double that records the encoded hashes it verifies."""

    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    def verify(self, raw_password: str, encoded: str) -> bool:
        self._calls.append(encoded)
        return check_password(raw_password, encoded)


class TestIdentitySecurity:
    def create_tenant(self, status: str = "active") -> TenantRow:
        return TenantRow.objects.using("default").create(
            name="demo", slug=f"demo-{uuid4().hex[:8]}", status=status
        )

    def create_user(
        self,
        tenant: TenantRow,
        username: str = "demo",
        password: str | None = "demo1234",
        *,
        is_active: bool = True,
        locked_until: datetime | None = None,
    ) -> UserRow:
        return UserRow.objects.using("default").create(
            tenant=tenant,
            username=username,
            role="member",
            password_hash=make_password(password) if password else None,
            is_active=is_active,
            locked_until=locked_until,
        )

    def post_login(self, client: Client, username: str, password: str, *, ip: str = "10.0.0.1"):
        return client.post(
            "/api/auth/login",
            data=json.dumps({"username": username, "password": password}),
            content_type="application/json",
            REMOTE_ADDR=ip,
        )

    @pytest.mark.django_db(transaction=True, databases=["default", "session"])
    def test_concurrent_failed_logins_increment_count_atomically(self) -> None:
        tenant = self.create_tenant()
        row = self.create_user(tenant, username="demo")
        workers = 8
        barrier = Barrier(workers)
        hasher = BarrierHasher(barrier)
        now = datetime.now(UTC)

        def attempt(index: int) -> str:
            try:
                AuthenticateUser(DjangoUserRepository(), hasher).execute(
                    "demo", f"wrong-{index}", now
                )
            except InvalidCredentials:
                return "rejected"
            finally:
                connections.close_all()
            return "accepted"

        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(attempt, range(workers)))

        assert outcomes == ["rejected"] * workers
        row.refresh_from_db(using="default")
        assert row.failed_login_count == workers
        assert row.locked_until is not None
        assert row.locked_until > now

    @pytest.mark.django_db(databases=["default", "session"])
    def test_all_login_failures_return_identical_status_and_envelope(self) -> None:
        tenant = self.create_tenant()
        self.create_user(tenant, username="wrong")
        self.create_user(tenant, username="inactive", is_active=False)
        suspended = self.create_tenant(status="suspended")
        self.create_user(suspended, username="tenant-off")
        self.create_user(
            tenant, username="locked", locked_until=datetime.now(UTC) + timedelta(minutes=15)
        )

        attempts = [
            ("ghost", "secret"),
            ("wrong", "not-demo1234"),
            ("inactive", "demo1234"),
            ("tenant-off", "demo1234"),
            ("locked", "demo1234"),
        ]
        responses = [
            self.post_login(Client(), username, password, ip=f"10.1.0.{index + 1}")
            for index, (username, password) in enumerate(attempts)
        ]

        envelopes = {
            (
                response.status_code,
                response.json()["code"],
                response.json()["message"],
            )
            for response in responses
        }
        assert envelopes == {(401, "UNAUTHENTICATED", "invalid username or password")}

    @pytest.mark.django_db(databases=["default", "session"])
    def test_username_uniqueness_is_case_insensitive(self) -> None:
        tenant = self.create_tenant()
        self.create_user(tenant, username="Admin")
        with pytest.raises(IntegrityError), transaction.atomic():
            self.create_user(tenant, username="admin")

    @pytest.mark.django_db(databases=["default", "session"])
    def test_login_matches_username_case_insensitively(self) -> None:
        tenant = self.create_tenant()
        self.create_user(tenant, username="Admin")
        response = self.post_login(Client(), "admin", "demo1234")
        assert response.status_code == 200
        assert response.json()["user"]["username"] == "Admin"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_save_login_success_refuses_when_db_row_is_locked(self) -> None:
        tenant = self.create_tenant()
        now = datetime.now(UTC)
        locked_until = now + timedelta(minutes=15)
        row = self.create_user(tenant, username="racer", locked_until=locked_until)
        row.failed_login_count = 5
        row.save(using="default", update_fields=["failed_login_count"])
        repo = DjangoUserRepository()
        snapshot = repo.find_by_id(row.id)
        assert snapshot is not None
        stale_unlocked_snapshot = replace(snapshot, locked_until=None, failed_login_count=0)

        assert repo.save_login_success(stale_unlocked_snapshot, now) is None

        row.refresh_from_db(using="default")
        assert row.failed_login_count == 5
        assert row.locked_until == locked_until
        assert row.last_login_at is None

    @pytest.mark.django_db(transaction=True, databases=["default", "session"])
    def test_correct_password_after_concurrent_lockout_does_not_login(self) -> None:
        tenant = self.create_tenant()
        row = self.create_user(tenant, username="demo")
        now = datetime.now(UTC)

        with pytest.raises(InvalidCredentials) as failure:
            AuthenticateUser(DjangoUserRepository(), LockoutDuringVerifyHasher(now)).execute(
                "demo", "demo1234", now
            )

        assert str(failure.value) == "invalid username or password"
        row.refresh_from_db(using="default")
        assert row.failed_login_count == 5
        assert row.locked_until is not None
        assert row.locked_until > now
        assert row.last_login_at is None

    @pytest.mark.django_db(transaction=True, databases=["default", "session"])
    def test_concurrent_failed_logins_at_threshold_lock_the_account(self) -> None:
        tenant = self.create_tenant()
        row = self.create_user(tenant, username="demo")
        workers = MAX_FAILED_LOGINS
        barrier = Barrier(workers)
        now = datetime.now(UTC)

        def attempt(index: int) -> str:
            try:
                AuthenticateUser(DjangoUserRepository(), BarrierHasher(barrier)).execute(
                    "demo", f"wrong-{index}", now
                )
            except InvalidCredentials:
                return "rejected"
            finally:
                connections.close_all()
            return "accepted"

        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(attempt, range(workers)))

        assert outcomes == ["rejected"] * workers
        row.refresh_from_db(using="default")
        assert row.failed_login_count == MAX_FAILED_LOGINS
        assert row.locked_until is not None
        assert row.locked_until > now

        with pytest.raises(InvalidCredentials):
            AuthenticateUser(DjangoUserRepository(), DjangoPasswordHasher()).execute(
                "demo", "demo1234", now + timedelta(seconds=1)
            )

    def test_dummy_password_hash_matches_configured_hasher_work_factor(self) -> None:
        hasher = identify_hasher(DUMMY_PASSWORD_HASH)
        default_hasher = identify_hasher(make_password("Valid-passphrase-2026"))
        assert hasher.algorithm == default_hasher.algorithm
        assert hasher.must_update(DUMMY_PASSWORD_HASH) is False
        assert check_password("secret", DUMMY_PASSWORD_HASH) is False

    def test_new_password_hashes_use_argon2id_with_owasp_minimum_parameters(self) -> None:
        encoded = make_password("Valid-passphrase-2026")
        assert encoded.startswith("argon2$argon2id$")
        params = extract_parameters(encoded.removeprefix("argon2"))
        assert params.memory_cost >= 19456
        assert params.time_cost >= 2
        assert params.parallelism >= 1

    def test_password_hashes_are_salted_uniquely(self) -> None:
        first = make_password("Valid-passphrase-2026")
        second = make_password("Valid-passphrase-2026")
        assert first != second
        assert check_password("Valid-passphrase-2026", first)
        assert check_password("Valid-passphrase-2026", second)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_legacy_pbkdf2_password_hash_still_authenticates(self) -> None:
        tenant = self.create_tenant()
        legacy_hash = PBKDF2PasswordHasher().encode(
            "Legacy-passphrase-2026", salt="legacysalt123456"
        )
        assert legacy_hash.startswith("pbkdf2_sha256$")
        UserRow.objects.using("default").create(
            tenant=tenant,
            username="legacy",
            role="member",
            password_hash=legacy_hash,
        )

        response = self.post_login(Client(), "legacy", "Legacy-passphrase-2026")

        assert response.status_code == 200
        assert response.json()["user"]["username"] == "legacy"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_unknown_user_and_wrong_password_verify_same_hasher_work_factor(self) -> None:
        tenant = self.create_tenant()
        row = self.create_user(tenant, username="demo")
        calls: list[str] = []

        use_case = AuthenticateUser(DjangoUserRepository(), RecordingHasher(calls))
        now = datetime.now(UTC)
        for username, password in (("ghost", "secret"), ("demo", "wrong")):
            with pytest.raises(InvalidCredentials):
                use_case.execute(username, password, now)

        assert len(calls) == 2
        assert calls[0] == DUMMY_PASSWORD_HASH
        assert calls[1] == row.password_hash
        assert calls[0].split("$")[:2] == calls[1].split("$")[:2]
