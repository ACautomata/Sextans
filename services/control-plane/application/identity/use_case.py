from __future__ import annotations

from datetime import datetime

from application.audit.model import UNKNOWN_TENANT_ID, AuditAction, AuditOutcome
from application.audit.repository import AuditSink
from application.identity.model import AccountLocked, InvalidCredentials, User
from application.identity.repository import PasswordHasher, UserRepository


class AuthenticateUser:
    """Local account login with lockout after repeated failures."""

    def __init__(
        self, users: UserRepository, hasher: PasswordHasher, audit: AuditSink | None = None
    ) -> None:
        self._users = users
        self._hasher = hasher
        self._audit = audit

    def execute(self, username: str, password: str, now: datetime) -> User:
        normalized = username.strip().lower()
        user = self._users.find_by_username(normalized)
        if user is None or user.password_hash is None:
            self._record_failure(None, normalized, "invalid_credentials")
            raise InvalidCredentials("invalid username or password")
        if not user.is_active:
            self._record_failure(user, normalized, "inactive_account")
            raise InvalidCredentials("invalid username or password")
        if user.is_locked(now):
            self._record_failure(user, normalized, "account_locked")
            raise AccountLocked("account temporarily locked")
        tenant = self._users.find_tenant(user.tenant_id)
        if tenant is None or not tenant.is_active:
            self._record_failure(user, normalized, "inactive_tenant")
            raise InvalidCredentials("invalid username or password")
        if not user.can_login(now):
            self._record_failure(user, normalized, "invalid_credentials")
            raise InvalidCredentials("invalid username or password")
        if not self._hasher.verify(password, user.password_hash):
            self._users.save_login_failure(user.record_login_failure(now))
            self._record_failure(user, normalized, "invalid_credentials")
            raise InvalidCredentials("invalid username or password")
        logged_in = user.record_login_success(now)
        self._users.save_login_success(logged_in, now)
        self._record_success(logged_in)
        return logged_in

    def _record_success(self, user: User) -> None:
        if self._audit is None:
            return
        self._audit.record(
            tenant_id=user.tenant_id,
            actor_id=user.id,
            action=AuditAction.LOGIN,
            resource_type="user",
            resource_id=user.id,
            detail={"method": "local"},
        )

    def _record_failure(self, user: User | None, username: str, reason: str) -> None:
        if self._audit is None:
            return
        self._audit.record(
            tenant_id=user.tenant_id if user is not None else UNKNOWN_TENANT_ID,
            actor_id=user.id if user is not None else None,
            action=AuditAction.LOGIN_FAILED,
            outcome=AuditOutcome.DENIED,
            resource_type="user",
            resource_id=user.id if user is not None else None,
            detail={"method": "local", "reason": reason, "username": username},
        )
