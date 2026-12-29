from __future__ import annotations

from application.archive.search import RawArchiveSearchIndexPolicy
from application.archive.use_case import BackfillRawArchiveSearch
from django.core.management.base import BaseCommand

from adapter.db.archive.search import DjangoRawArchiveSearchRepository


class Command(BaseCommand):
    help = "Backfill canonical raw archive bigram search projection idempotently"

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=500)
        parser.add_argument("--max-records", type=int, default=None)

    def handle(self, *args, **options):
        repository = DjangoRawArchiveSearchRepository()
        use_case = BackfillRawArchiveSearch(
            repository=repository,
            objects=repository.objects(),
            policy=RawArchiveSearchIndexPolicy(),
            batch_size=options["batch_size"],
        )
        report = use_case.execute(max_records=options["max_records"])
        self.stdout.write(
            f"indexed {report.indexed} canonical raw archive records; "
            f"skipped {report.skipped}"
        )
        for anomaly in report.anomalies:
            self.stderr.write(
                f"skipped record_id={anomaly.record_id} "
                f"object_key={anomaly.object_key} reason={anomaly.kind} "
                f"detail={anomaly.detail}"
            )
