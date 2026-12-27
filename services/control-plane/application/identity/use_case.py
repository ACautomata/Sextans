from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from application.audit.model import UNKNOWN_TENANT_ID, AuditAction, AuditOutcome
from application.audit.repository import AuditSink
from application.identity.model import (
    InvalidCredentials,
    InvalidIdentityInput,
    Tenant,
    User,
)
from application.identity.password import PasswordPolicy
from application.identity.repository import (
    PasswordHasher,
    TenantProvisioningRepository,
    UserRepository,
)

# Verified against unknown usernames so their timing matches a real account.
DUMMY_PASSWORD_HASH = (
    "argon2$argon2id$v=19$m=102400,t=2,p=8$bGtLcmFaZ2ltRGZmNUlPc0NNWkE0Qg$"
    "cc0JQnECI43U1IgAtmJrmhMt0p35zKvjGlMA9uEX1S4"
)


class AuthenticateUser:
    """Local account login with lockout after repeated failures."""

    INVALID_MESSAGE = "invalid username or password"

    def __init__(
        self, users: UserRepository, hasher: PasswordHasher, audit: AuditSink | None = None
    ) -> None:
        self._users = users
        self._hasher = hasher
        self._audit = audit

    def execute(self, username: str, password: str, now: datetime) -> User:
        normalized = username.strip().lower()
        user = self._users.find_by_username(normalized)
        has_password = user is not None and user.password_hash is not None
        encoded = user.password_hash if has_password else DUMMY_PASSWORD_HASH
        password_matches = self._hasher.verify(password, encoded)
        if user is None or not has_password:
            self._record_failure(None, normalized, "invalid_credentials")
            raise InvalidCredentials(self.INVALID_MESSAGE)
        if not user.is_active:
            self._record_failure(user, normalized, "inactive_account")
            raise InvalidCredentials(self.INVALID_MESSAGE)
        if user.is_locked(now):
            self._record_failure(user, normalized, "account_locked")
            raise InvalidCredentials(self.INVALID_MESSAGE)
        tenant = self._users.find_tenant(user.tenant_id)
        if tenant is None or not tenant.is_active:
            self._record_failure(user, normalized, "inactive_tenant")
            raise InvalidCredentials(self.INVALID_MESSAGE)
        if not password_matches:
            self._users.record_login_failure(user.id, now)
            self._record_failure(user, normalized, "invalid_credentials")
            raise InvalidCredentials(self.INVALID_MESSAGE)
        logged_in = self._users.save_login_success(user, now)
        if logged_in is None:
            # Another request locked the account after our snapshot was read.
            self._record_failure(user, normalized, "account_locked")
            raise InvalidCredentials(self.INVALID_MESSAGE)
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


class CreateTenantAdmin:
    """Provision an active tenant and its initial admin account."""

    def __init__(
        self,
        identities: TenantProvisioningRepository,
        hasher: PasswordHasher,
        policy: PasswordPolicy | None = None,
    ) -> None:
        self._identities = identities
        self._hasher = hasher
        self._policy = policy if policy is not None else PasswordPolicy()

    def execute(
        self,
        *,
        tenant_name: str,
        tenant_slug: str,
        username: str,
        password: str,
        email: str | None = None,
        display_name: str | None = None,
    ) -> tuple[Tenant, User]:
        tenant = Tenant.create(name=tenant_name, slug=tenant_slug)
        user = User.create(
            tenant_id=tenant.id,
            username=username,
            role="admin",
            email=email,
            display_name=display_name,
        )
        self._policy.validate(
            password,
            username=user.username,
            tenant_slug=tenant.slug,
            tenant_name=tenant.name,
        )
        if self._identities.find_tenant_by_slug(tenant.slug) is not None:
            raise InvalidIdentityInput(f"tenant slug already exists: {tenant.slug}")
        if self._identities.find_by_username(user.username) is not None:
            raise InvalidIdentityInput(f"username already exists: {user.username}")
        admin = replace(user, password_hash=self._hasher.hash(password))
        self._identities.create_tenant_admin(tenant, admin)
        return tenant, admin
