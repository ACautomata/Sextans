from __future__ import annotations

from uuid import UUID

from application.identity.model import Tenant

from adapter.db.identity.models import Tenant as TenantRow


class DjangoTenantDirectory:
    """Reads tenants from the identity database for admin tenant-ownership checks."""

    @staticmethod
    def _tenant(row: TenantRow) -> Tenant:
        return Tenant(id=row.id, name=row.name, slug=row.slug, status=row.status)

    def find_tenant(self, tenant_id: UUID) -> Tenant | None:
        row = TenantRow.objects.using("default").filter(id=tenant_id).first()
        return self._tenant(row) if row is not None else None

    def list_active_tenants(self) -> list[Tenant]:
        rows = TenantRow.objects.using("default").filter(status="active").order_by("name", "id")
        return [self._tenant(row) for row in rows]
