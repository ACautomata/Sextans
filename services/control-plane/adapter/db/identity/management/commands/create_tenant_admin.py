from __future__ import annotations

import getpass
import os
import sys
from pathlib import Path

from application.admin_identity.use_case import CreateTenantAdmin
from application.identity.model import InvalidIdentityInput
from application.identity.password import PasswordPolicy
from django.core.management.base import BaseCommand, CommandError

from adapter.db.repositories import DjangoAdminAccountRepository, DjangoPasswordHasher

BLOCKLIST_ENV_VAR = "SEXTANS_ADMIN_PASSWORD_BLOCKLIST_FILE"


class Command(BaseCommand):
    help = "Create an active tenant and its initial administrator account"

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
                "Initial admin password (insecure: visible in shell history, process "
                "arguments and process list; prefer --password-stdin or the interactive prompt)"
            ),
        )
        parser.add_argument(
            "--password-stdin",
            action="store_true",
            help=(
                "Read the initial admin password from one line on standard input "
                "(keeps it out of shell history and process arguments)"
            ),
        )

    def handle(self, *args, **options):
        password = self._resolve_password(options["password"], options["password_stdin"])
        policy = PasswordPolicy(blocked_passwords=self._extra_blocked_passwords())
        use_case = CreateTenantAdmin(
            DjangoAdminAccountRepository(), DjangoPasswordHasher(), policy=policy
        )
        try:
            tenant, admin = use_case.execute(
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
            f"created tenant {tenant.slug} ({tenant.id}) with admin {admin.username} ({admin.id})"
        )

    def _resolve_password(self, password: str | None, password_stdin: bool) -> str:
        if password is not None and password_stdin:
            raise CommandError("use either --password or --password-stdin, not both")
        if password is not None:
            return password
        if password_stdin:
            return self._read_stdin_password()
        env_password = os.environ.get("SEXTANS_ADMIN_PASSWORD")
        if env_password:
            return env_password
        if not sys.stdin.isatty():
            raise CommandError(
                "non-interactive mode requires --password-stdin, --password or "
                "SEXTANS_ADMIN_PASSWORD; pipe the password to --password-stdin"
            )
        entered = getpass.getpass("Admin password: ")
        confirmation = getpass.getpass("Confirm admin password: ")
        if entered != confirmation:
            raise CommandError("passwords do not match")
        return entered

    def _read_stdin_password(self) -> str:
        if sys.stdin.isatty():
            raise CommandError(
                "--password-stdin requires piped input, not a terminal; use -T when "
                "running docker compose exec"
            )
        line = sys.stdin.readline()
        if not line:
            raise CommandError("no password was provided on standard input")
        return line.rstrip("\r\n")

    def _extra_blocked_passwords(self) -> tuple[str, ...]:
        path = os.environ.get(BLOCKLIST_ENV_VAR)
        if not path:
            return ()
        try:
            content = Path(path).read_text(encoding="utf-8")
        except OSError as error:
            raise CommandError(f"cannot read {BLOCKLIST_ENV_VAR}: {error}") from error
        return tuple(line for line in content.splitlines() if line.strip())
