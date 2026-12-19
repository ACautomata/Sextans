import os

from django.core.management.base import BaseCommand

from adapter.events.outbox_relay import OutboxRelay
from adapter.events.worker_health import OutboxRelayReadiness, WorkerHealthEndpoint


class Command(BaseCommand):
    help = "Relay pending outbox events to Redis Streams"

    def handle(self, *args, **options):
        relay = OutboxRelay()
        service = os.environ.get("SERVICE_NAME", "control-plane-outbox-relay")
        endpoint = WorkerHealthEndpoint(
            service=service,
            port=int(os.environ.get("RELAY_PORT", "8011")),
            readiness=OutboxRelayReadiness(relay.outbox, relay.redis_client).checks,
            metrics=relay.metrics,
        ).start()
        try:
            relay.run_forever()
        finally:
            endpoint.stop()
