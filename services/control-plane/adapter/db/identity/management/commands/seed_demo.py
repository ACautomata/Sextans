from __future__ import annotations

from django.contrib.auth.hashers import make_password
from django.core.management.base import BaseCommand
from sextans_common import DEMO_TENANT_ID

from adapter.db.identity.models import Tenant, User


class Command(BaseCommand):
    help = "Create the demo tenant and local accounts (idempotent)"

    def handle(self, *args, **options):
        tenant, _ = Tenant.objects.using("default").get_or_create(
            slug="demo", defaults={"id": DEMO_TENANT_ID, "name": "演示租户"}
        )
        accounts = [
            ("demo", "demo1234", "member", "演示用户"),
            ("admin", "admin1234", "admin", "租户管理员"),
            ("viewer", "viewer1234", "viewer", "只读用户"),
        ]
        for username, password, role, display_name in accounts:
            user, created = User.objects.using("default").get_or_create(
                username=username,
                defaults={
                    "tenant": tenant,
                    "role": role,
                    "display_name": display_name,
                    "password_hash": make_password(password),
                },
            )
            if not created and not user.password_hash:
                user.password_hash = make_password(password)
                user.save(using="default", update_fields=["password_hash"])
            self.stdout.write(f"account {username} ready (role={role})")
