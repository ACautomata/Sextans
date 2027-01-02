from __future__ import annotations

from application.admin_identity.model import SetupTokenMisconfigured
from application.admin_identity.use_case import AdminBootstrapService
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from adapter.db.repositories import (
    DjangoAdminAccountRepository,
    DjangoAdminSetupRepository,
    DjangoPasswordHasher,
)


class Command(BaseCommand):
    help = "Print the one-time administrator bootstrap setup token when no administrator exists"

    def handle(self, *args, **options):
        service = AdminBootstrapService(
            DjangoAdminAccountRepository(),
            DjangoAdminSetupRepository(),
            DjangoPasswordHasher(),
            operator_token=settings.ADMIN_SETUP_TOKEN,
        )
        if service.is_initialized():
            self.stdout.write("administrator already initialized; bootstrap is closed")
            return
        try:
            token = service.ensure_token(log=False)
        except SetupTokenMisconfigured as error:
            raise CommandError(str(error)) from error
        self.stdout.write(f"管理员引导一次性 setup 口令：{token}")
