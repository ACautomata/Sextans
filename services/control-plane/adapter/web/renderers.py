from __future__ import annotations

from rest_framework.renderers import BaseRenderer


class EventStreamRenderer(BaseRenderer):
    """Allows DRF negotiation for browser EventSource ``Accept: text/event-stream``."""

    media_type = "text/event-stream"
    format = "event-stream"
    charset = None

    def render(self, data, accepted_media_type=None, renderer_context=None):
        return data
