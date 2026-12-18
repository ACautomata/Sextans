from django.core.management.base import BaseCommand

from adapter.events.consumer import EventConsumer


class Command(BaseCommand):
    help = "Consume agent runtime events from Redis Streams and persist messages"

    def handle(self, *args, **options):
        EventConsumer().run_forever()
