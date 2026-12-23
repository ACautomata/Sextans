from __future__ import annotations

from uuid import uuid4

from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from django.contrib.auth.hashers import make_password
from django.test import Client


class TenantFixtures:
    def create(self, slug: str | None = None) -> TenantRow:
        return TenantRow.objects.using("default").create(
            name="演示租户", slug=slug or f"demo-{uuid4().hex[:8]}"
        )


class UserFixtures:
    def __init__(self, tenants: TenantFixtures) -> None:
        self._tenants = tenants

    def create(
        self,
        role: str = "member",
        tenant: TenantRow | None = None,
        username: str | None = None,
        password: str | None = None,
    ) -> UserRow:
        tenant = tenant or self._tenants.create()
        return UserRow.objects.using("default").create(
            tenant=tenant,
            username=username or f"user-{uuid4().hex[:8]}",
            role=role,
            email=f"{uuid4().hex[:6]}@example.com",
            password_hash=make_password(password) if password else "not-a-real-hash",
        )

    def login(self, client: Client, user: UserRow) -> None:
        session = client.session
        session["user_id"] = str(user.id)
        session.save()


tenants = TenantFixtures()
users = UserFixtures(tenants)
