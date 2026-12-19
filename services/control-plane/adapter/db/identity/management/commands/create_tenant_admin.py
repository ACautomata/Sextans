from __future__ import annotations

import getpass
import os
import sys

from application.identity.model import InvalidIdentityInput
from application.identity.use_case import CreateTenantAdmin
from django.core.management.base import BaseCommand, CommandError

from adapter.db.repositories import DjangoPasswordHasher, DjangoUserRepository


class Command(BaseCommand):
    help = "Create an active tenant and its initial admin account"

    def add_arguments(self, parser):
        parser.add_argument("--tenant-name", required=True, help="Tenant display name")
        parser.add_argument("--tenant-slug", required=True, help="Unique tenant slug")
        parser.add_argument("--username", required=True, help="Initial admin username")
        parser.add_argument("--email", default=None, help="Initial admin email address")
        parser.add_argument(
            "--display-name", default=None, help="Initial admin display name"
        )
        parser.add_argument(
            "--password",
            default=None,
            help=(
                "Initial admin password (defaults to SEXTANS_ADMIN_PASSWORD, "
                "or an interactive prompt)"
            ),
        )

    def handle(self, *args, **options):
        password = self._resolve_password(options["password"])
        use_case = CreateTenantAdmin(DjangoUserRepository(), DjangoPasswordHasher())
        try:
            tenant, user = use_case.execute(
                tenant_name=options["tenant_name"],
                tenant_slug=options["tenant_slug"],
                username=options["username"],
                password=password,
                email=options["email"],
                display_name=options["display_name"],
            )
        except InvalidIdentityInput as error:
            raise CommandError(str(error)) from error
        self.stdout.write(
            f"created tenant {tenant.slug} ({tenant.id}) with admin {user.username} ({user.id})"
        )

    def _resolve_password(self, password: str | None) -> str:
        if password is not None:
            return password
        env_password = os.environ.get("SEXTANS_ADMIN_PASSWORD")
        if env_password:
            return env_password
        if not sys.stdin.isatty():
            raise CommandError(
                "--password or SEXTANS_ADMIN_PASSWORD is required in non-interactive mode"
            )
        entered = getpass.getpass("Admin password: ")
        confirmation = getpass.getpass("Confirm admin password: ")
        if entered != confirmation:
            raise CommandError("passwords do not match")
        return entered
