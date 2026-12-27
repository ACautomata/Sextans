from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

from sextans.common import Uuid7

ROLES = ("admin", "member", "viewer")
MAX_FAILED_LOGINS = 5
LOCKOUT_MINUTES = 15


class IdentityError(Exception):
    pass


class InvalidCredentials(IdentityError):
    pass


class InvalidIdentityInput(IdentityError):
    pass


class AccountLocked(IdentityError):
    def __init__(self, message: str, *, locked_until: datetime | None = None) -> None:
        super().__init__(message)
        self.locked_until = locked_until


@dataclass(frozen=True)
class Tenant:
    id: UUID
    name: str
    slug: str
    status: str = "active"

    @classmethod
    def create(cls, *, name: str, slug: str) -> Tenant:
        clean_name = name.strip()
        clean_slug = slug.strip()
        if not clean_name:
            raise InvalidIdentityInput("tenant name is required")
        if not clean_slug:
            raise InvalidIdentityInput("tenant slug is required")
        return cls(id=Uuid7.new(), name=clean_name, slug=clean_slug)

    @property
    def is_active(self) -> bool:
        return self.status == "active"


@dataclass(frozen=True)
class User:
    id: UUID
    tenant_id: UUID
    username: str
    role: str
    is_active: bool = True
    email: str | None = None
    display_name: str | None = None
    password_hash: str | None = None
    failed_login_count: int = 0
    locked_until: datetime | None = None
    last_login_at: datetime | None = None

    @classmethod
    def create(
        cls,
        *,
        tenant_id: UUID,
        username: str,
        role: str = "member",
        email: str | None = None,
        display_name: str | None = None,
        password_hash: str | None = None,
    ) -> User:
        clean_username = username.strip()
        if not clean_username:
            raise InvalidIdentityInput("username is required")
        clean_email = email.strip() if email is not None else None
        clean_display_name = display_name.strip() if display_name is not None else None
        return cls(
            id=Uuid7.new(),
            tenant_id=tenant_id,
            username=clean_username,
            role=role,
            email=clean_email or None,
            display_name=clean_display_name or None,
            password_hash=password_hash,
        )

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise IdentityError(f"unknown role: {self.role}")

    @property
    def is_authenticated(self) -> bool:
        return True

    def is_locked(self, now: datetime) -> bool:
        return self.locked_until is not None and self.locked_until > now

    def can_login(self, now: datetime) -> bool:
        return self.is_active and not self.is_locked(now)

    def can_create_session(self) -> bool:
        return self.is_active and self.role in ("admin", "member")

    def can_view_all_sessions(self) -> bool:
        return self.role in ("admin", "viewer")

    def can_access_session(self, session_owner_id: UUID, session_tenant_id: UUID) -> bool:
        if session_tenant_id != self.tenant_id:
            return False
        return self.can_view_all_sessions() or session_owner_id == self.id

    def can_write_session(self, session_owner_id: UUID, session_tenant_id: UUID) -> bool:
        return (
            self.can_create_session()
            and session_tenant_id == self.tenant_id
            and session_owner_id == self.id
        )

    def record_login_failure(self, now: datetime) -> User:
        count = self.failed_login_count + 1
        locked_until = (
            now + timedelta(minutes=LOCKOUT_MINUTES) if count >= MAX_FAILED_LOGINS else None
        )
        return replace(self, failed_login_count=count, locked_until=locked_until)

    def record_login_success(self, now: datetime) -> User:
        return replace(
            self, failed_login_count=0, locked_until=None, last_login_at=now
        )
