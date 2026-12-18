from __future__ import annotations

from datetime import datetime
from typing import Protocol
from uuid import UUID

from application.identity.model import Tenant, User


class UserRepository(Protocol):
    def find_by_username(self, username: str) -> User | None: ...

    def find_by_id(self, user_id: UUID) -> User | None: ...

    def find_tenant(self, tenant_id: UUID) -> Tenant | None: ...

    def save_login_failure(self, user: User) -> None: ...

    def save_login_success(self, user: User, now: datetime) -> None: ...


class PasswordHasher(Protocol):
    def verify(self, raw_password: str, encoded: str) -> bool: ...
