from django.core.management.base import BaseCommand

from adapter.events.outbox_relay import OutboxRelay


class Command(BaseCommand):
    help = "Relay pending outbox events to Redis Streams"

    def handle(self, *args, **options):
        OutboxRelay().run_forever()
