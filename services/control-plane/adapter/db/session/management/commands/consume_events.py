import os

from application.audit.use_case import AuditRecorder
from django.core.management.base import BaseCommand

from adapter.db.repositories import DjangoAuditRepository
from adapter.events.consumer import EventConsumer
from adapter.events.worker_health import EventConsumerReadiness, WorkerHealthEndpoint


class Command(BaseCommand):
    help = "Consume agent runtime events from Redis Streams and persist messages"

    def handle(self, *args, **options):
        consumer = EventConsumer(audit=AuditRecorder(DjangoAuditRepository()))
        service = os.environ.get("SERVICE_NAME", "control-plane-consumer")
        endpoint = WorkerHealthEndpoint(
            service=service,
            port=int(os.environ.get("CONSUMER_PORT", "8012")),
            readiness=EventConsumerReadiness(consumer.redis_client).checks,
        ).start()
        try:
            consumer.run_forever()
        finally:
            endpoint.stop()
