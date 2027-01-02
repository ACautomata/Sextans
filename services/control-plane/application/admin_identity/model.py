from __future__ import annotations

import hmac
import secrets
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

from sextans.common import Uuid7

MAX_FAILED_LOGINS = 5
LOCKOUT_MINUTES = 15


class AdminIdentityError(Exception):
    pass


class InvalidAdminCredentials(AdminIdentityError):
    pass


class InvalidAdminInput(AdminIdentityError):
    pass


class AdminLocked(AdminIdentityError):
    def __init__(self, message: str, *, locked_until: datetime | None = None) -> None:
        super().__init__(message)
        self.locked_until = locked_until


class SetupAlreadyCompleted(AdminIdentityError):
    pass


class InvalidSetupToken(AdminIdentityError):
    pass


class SetupLocked(AdminIdentityError):
    def __init__(self, message: str, *, locked_until: datetime | None = None) -> None:
        super().__init__(message)
        self.locked_until = locked_until


class SetupTokenMisconfigured(AdminIdentityError):
    pass


@dataclass(frozen=True)
class AdminAccount:
    """A management-portal identity, separate from workbench users."""

    id: UUID
    username: str
    password_hash: str
    is_active: bool = True
    email: str | None = None
    display_name: str | None = None
    failed_login_count: int = 0
    locked_until: datetime | None = None
    last_login_at: datetime | None = None

    @classmethod
    def create(
        cls,
        *,
        username: str,
        password_hash: str = "",
        email: str | None = None,
        display_name: str | None = None,
    ) -> AdminAccount:
        clean_username = username.strip()
        if not clean_username:
            raise InvalidAdminInput("username is required")
        clean_email = email.strip() if email is not None else None
        clean_display_name = display_name.strip() if display_name is not None else None
        return cls(
            id=Uuid7.new(),
            username=clean_username,
            password_hash=password_hash,
            email=clean_email or None,
            display_name=clean_display_name or None,
        )

    @property
    def is_authenticated(self) -> bool:
        return True

    def is_locked(self, now: datetime) -> bool:
        return self.locked_until is not None and self.locked_until > now

    def can_login(self, now: datetime) -> bool:
        return self.is_active and not self.is_locked(now)

    def record_login_failure(self, now: datetime) -> AdminAccount:
        count = self.failed_login_count + 1
        locked_until = (
            now + timedelta(minutes=LOCKOUT_MINUTES) if count >= MAX_FAILED_LOGINS else None
        )
        return replace(self, failed_login_count=count, locked_until=locked_until)

    def record_login_success(self, now: datetime) -> AdminAccount:
        return replace(self, failed_login_count=0, locked_until=None, last_login_at=now)


@dataclass(frozen=True)
class AdminSetupState:
    """Not-yet-initialised bootstrap state shared by every control-plane instance."""

    setup_token: str | None = None
    failed_attempts: int = 0
    locked_until: datetime | None = None

    def is_locked(self, now: datetime) -> bool:
        return self.locked_until is not None and self.locked_until > now

    def record_failure(self, now: datetime) -> AdminSetupState:
        count = self.failed_attempts + 1
        locked_until = (
            now + timedelta(minutes=LOCKOUT_MINUTES) if count >= MAX_FAILED_LOGINS else None
        )
        return replace(self, failed_attempts=count, locked_until=locked_until)

    def with_token(self, token: str) -> AdminSetupState:
        return replace(self, setup_token=token)

    def closed(self) -> AdminSetupState:
        return replace(self, setup_token=None, failed_attempts=0, locked_until=None)


class AdminSetupTokenPolicy:
    """One-time setup token strength and comparison rules."""

    MIN_LENGTH = 16
    GENERATED_BYTES = 32

    def validate_operator_token(self, token: str) -> str:
        if not isinstance(token, str) or any(
            unicodedata.category(character) in ("Cc", "Cs") for character in token
        ):
            raise SetupTokenMisconfigured("ADMIN_SETUP_TOKEN contains invalid characters")
        if len(token) < self.MIN_LENGTH:
            raise SetupTokenMisconfigured(
                f"ADMIN_SETUP_TOKEN must be at least {self.MIN_LENGTH} characters"
            )
        return token

    def generate(self) -> str:
        return secrets.token_urlsafe(self.GENERATED_BYTES)

    def matches(self, candidate: str, expected: str) -> bool:
        if not isinstance(candidate, str) or not isinstance(expected, str):
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))
