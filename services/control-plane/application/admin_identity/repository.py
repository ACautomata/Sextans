from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Protocol
from uuid import UUID

from application.admin_identity.model import AdminAccount, AdminSetupState
from application.identity.model import Tenant


class AdminAccountRepository(Protocol):
    def find_by_username(self, username: str) -> AdminAccount | None: ...

    def find_by_id(self, admin_id: UUID) -> AdminAccount | None: ...

    def has_any(self) -> bool: ...

    def record_login_failure(self, admin_id: UUID, now: datetime) -> AdminAccount: ...

    def save_login_success(self, admin: AdminAccount, now: datetime) -> AdminAccount | None: ...


class AdminSetupRepository(Protocol):
    def ensure_state(self) -> AdminSetupState: ...

    def load_state(self) -> AdminSetupState | None: ...

    def update_state(
        self, mutate: Callable[[AdminSetupState], AdminSetupState]
    ) -> AdminSetupState: ...

    def claim_setup_token(self, candidate: str) -> tuple[AdminSetupState, bool]: ...

    def complete_bootstrap(self, admin: AdminAccount) -> bool: ...


class AdminTenantProvisioningRepository(Protocol):
    def find_tenant_by_slug(self, slug: str) -> Tenant | None: ...

    def find_by_username(self, username: str) -> AdminAccount | None: ...

    def create_tenant_admin(self, tenant: Tenant, admin: AdminAccount) -> None: ...


class PasswordHasher(Protocol):
    def hash(self, raw_password: str) -> str: ...

    def verify(self, raw_password: str, encoded: str) -> bool: ...


class AdminAuditSink(Protocol):
    def record(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID | None,
        action: str,
        outcome: str = "success",
        resource_type: str | None = None,
        resource_id: UUID | None = None,
        detail: dict | None = None,
    ) -> object: ...
