from __future__ import annotations

from datetime import datetime

from application.identity.model import AccountLocked, InvalidCredentials, User
from application.identity.repository import PasswordHasher, UserRepository


class AuthenticateUser:
    """Local account login with lockout after repeated failures."""

    def __init__(self, users: UserRepository, hasher: PasswordHasher) -> None:
        self._users = users
        self._hasher = hasher

    def execute(self, username: str, password: str, now: datetime) -> User:
        normalized = username.strip().lower()
        user = self._users.find_by_username(normalized)
        if user is None or user.password_hash is None:
            raise InvalidCredentials("invalid username or password")
        if not user.is_active:
            raise InvalidCredentials("invalid username or password")
        if user.is_locked(now):
            raise AccountLocked("account temporarily locked")
        tenant = self._users.find_tenant(user.tenant_id)
        if tenant is None or not tenant.is_active:
            raise InvalidCredentials("invalid username or password")
        if not user.can_login(now):
            raise InvalidCredentials("invalid username or password")
        if not self._hasher.verify(password, user.password_hash):
            self._users.save_login_failure(user.record_login_failure(now))
            raise InvalidCredentials("invalid username or password")
        logged_in = user.record_login_success(now)
        self._users.save_login_success(logged_in, now)
        return logged_in

