from __future__ import annotations

from application.audit.use_case import PurgeAuditLogs
from django.conf import settings
from django.core.management.base import BaseCommand

from adapter.db.repositories import DjangoAuditRepository


class Command(BaseCommand):
    help = "Purge audit log entries older than the configured retention window"

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=None,
            help="Retention window in days (defaults to AUDIT_RETENTION_DAYS)",
        )

    def handle(self, *args, **options):
        days = options["days"]
        if days is None:
            days = settings.AUDIT_RETENTION_DAYS
        deleted = PurgeAuditLogs(DjangoAuditRepository()).execute(days)
        self.stdout.write(
            f"purged {deleted} audit log entries older than {days} days"
        )
