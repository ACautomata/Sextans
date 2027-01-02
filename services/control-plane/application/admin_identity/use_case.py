from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime

from application.admin_identity.model import (
    AdminAccount,
    AdminSetupTokenPolicy,
    InvalidAdminCredentials,
    InvalidAdminInput,
    InvalidSetupToken,
    SetupAlreadyCompleted,
    SetupLocked,
)
from application.admin_identity.repository import (
    AdminAccountRepository,
    AdminSetupRepository,
    AdminTenantProvisioningRepository,
    PasswordHasher,
)
from application.audit.model import UNKNOWN_TENANT_ID, AuditAction, AuditOutcome
from application.audit.repository import AuditSink
from application.identity.model import InvalidIdentityInput, Tenant
from application.identity.password import PasswordPolicy
from application.identity.use_case import DUMMY_PASSWORD_HASH

logger = logging.getLogger(__name__)


class AuthenticateAdmin:
    """Administrator login with the shared password and lockout baseline."""

    INVALID_MESSAGE = "invalid username or password"

    def __init__(
        self, admins: AdminAccountRepository, hasher: PasswordHasher, audit: AuditSink | None = None
    ) -> None:
        self._admins = admins
        self._hasher = hasher
        self._audit = audit

    def execute(self, username: str, password: str, now: datetime) -> AdminAccount:
        normalized = username.strip().lower()
        admin = self._admins.find_by_username(normalized)
        has_password = admin is not None and bool(admin.password_hash)
        encoded = admin.password_hash if has_password else DUMMY_PASSWORD_HASH
        password_matches = self._hasher.verify(password, encoded)
        if admin is None or not has_password:
            self._record_failure(None, normalized, "invalid_credentials")
            raise InvalidAdminCredentials(self.INVALID_MESSAGE)
        if not admin.is_active:
            self._record_failure(admin, normalized, "inactive_account")
            raise InvalidAdminCredentials(self.INVALID_MESSAGE)
        if admin.is_locked(now):
            self._record_failure(admin, normalized, "account_locked")
            raise InvalidAdminCredentials(self.INVALID_MESSAGE)
        if not password_matches:
            self._admins.record_login_failure(admin.id, now)
            self._record_failure(admin, normalized, "invalid_credentials")
            raise InvalidAdminCredentials(self.INVALID_MESSAGE)
        logged_in = self._admins.save_login_success(admin, now)
        if logged_in is None:
            self._record_failure(admin, normalized, "account_locked")
            raise InvalidAdminCredentials(self.INVALID_MESSAGE)
        self._record_success(logged_in, method="password")
        return logged_in

    def _record_success(self, admin: AdminAccount, *, method: str) -> None:
        if self._audit is None:
            return
        self._audit.record(
            tenant_id=UNKNOWN_TENANT_ID,
            actor_id=admin.id,
            action=AuditAction.LOGIN,
            resource_type="admin_account",
            resource_id=admin.id,
            detail={"method": method},
        )

    def _record_failure(self, admin: AdminAccount | None, username: str, reason: str) -> None:
        if self._audit is None:
            return
        self._audit.record(
            tenant_id=UNKNOWN_TENANT_ID,
            actor_id=admin.id if admin is not None else None,
            action=AuditAction.LOGIN_FAILED,
            outcome=AuditOutcome.DENIED,
            resource_type="admin_account",
            resource_id=admin.id if admin is not None else None,
            detail={"method": "password", "reason": reason, "username": username},
        )


class AdminBootstrapService:
    """First-administrator bootstrap gated by a one-time, out-of-band setup token."""

    def __init__(
        self,
        accounts: AdminAccountRepository,
        setup: AdminSetupRepository,
        hasher: PasswordHasher,
        *,
        operator_token: str = "",
        policy: PasswordPolicy | None = None,
        token_policy: AdminSetupTokenPolicy | None = None,
        audit: AuditSink | None = None,
    ) -> None:
        self._accounts = accounts
        self._setup = setup
        self._hasher = hasher
        self._operator_token = operator_token
        self._policy = policy if policy is not None else PasswordPolicy()
        self._token_policy = token_policy if token_policy is not None else AdminSetupTokenPolicy()
        self._audit = audit

    def is_initialized(self) -> bool:
        return self._accounts.has_any()

    def ensure_token(self, *, log: bool = True) -> str | None:
        """Return the active setup token, generating and persisting one when needed."""
        if self._accounts.has_any():
            return None
        self._setup.ensure_state()
        if self._operator_token:
            return self._token_policy.validate_operator_token(self._operator_token)
        state, claimed = self._setup.claim_setup_token(self._token_policy.generate())
        token = state.setup_token
        if claimed and log and token:
            logger.warning("管理员引导一次性 setup 口令：%s", token)
        return token

    def status(self) -> bool:
        """Return whether an administrator exists; ensures the token is printed once."""
        initialized = self._accounts.has_any()
        if not initialized:
            self.ensure_token(log=True)
        return initialized

    def create(
        self,
        *,
        setup_token: str,
        username: str,
        password: str,
        email: str | None = None,
        display_name: str | None = None,
        now: datetime,
    ) -> AdminAccount:
        if self._accounts.has_any():
            raise SetupAlreadyCompleted("administrator already initialized")
        state = self._setup.ensure_state()
        if state.is_locked(now):
            raise SetupLocked("setup token verification is locked", locked_until=state.locked_until)
        expected = self.ensure_token(log=False)
        if expected is None:
            raise SetupAlreadyCompleted("administrator already initialized")
        if not self._token_policy.matches(setup_token, expected):
            self._setup.update_state(lambda current: current.record_failure(now))
            self._record_failure("invalid_setup_token")
            raise InvalidSetupToken("invalid setup token")
        account = AdminAccount.create(
            username=username, email=email, display_name=display_name
        )
        try:
            self._policy.validate(password, username=account.username)
        except InvalidIdentityInput as error:
            raise InvalidAdminInput(str(error)) from error
        hashed = replace(account, password_hash=self._hasher.hash(password))
        if not self._setup.complete_bootstrap(hashed):
            raise SetupAlreadyCompleted("administrator already initialized")
        self._record_success(hashed)
        return hashed

    def _record_success(self, admin: AdminAccount) -> None:
        if self._audit is None:
            return
        self._audit.record(
            tenant_id=UNKNOWN_TENANT_ID,
            actor_id=admin.id,
            action=AuditAction.LOGIN,
            resource_type="admin_account",
            resource_id=admin.id,
            detail={"method": "bootstrap"},
        )

    def _record_failure(self, reason: str) -> None:
        if self._audit is None:
            return
        self._audit.record(
            tenant_id=UNKNOWN_TENANT_ID,
            actor_id=None,
            action=AuditAction.LOGIN_FAILED,
            outcome=AuditOutcome.DENIED,
            resource_type="admin_account",
            detail={"method": "bootstrap", "reason": reason},
        )


class CreateTenantAdmin:
    """Provision an active tenant and its initial administrator account."""

    def __init__(
        self,
        identities: AdminTenantProvisioningRepository,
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
    ) -> tuple[Tenant, AdminAccount]:
        tenant = Tenant.create(name=tenant_name, slug=tenant_slug)
        try:
            admin = AdminAccount.create(username=username, email=email, display_name=display_name)
        except InvalidAdminInput as error:
            raise InvalidIdentityInput(str(error)) from error
        self._policy.validate(
            password,
            username=admin.username,
            tenant_slug=tenant.slug,
            tenant_name=tenant.name,
        )
        if self._identities.find_tenant_by_slug(tenant.slug) is not None:
            raise InvalidIdentityInput(f"tenant slug already exists: {tenant.slug}")
        if self._identities.find_by_username(admin.username) is not None:
            raise InvalidIdentityInput(f"username already exists: {admin.username}")
        admin = replace(admin, password_hash=self._hasher.hash(password))
        self._identities.create_tenant_admin(tenant, admin)
        return tenant, admin

