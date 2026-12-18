from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from uuid import UUID

import redis.asyncio as aioredis
from django.conf import settings
from sextans_common import SessionEventStream
from sextans_contracts import SSEEvent

logger = logging.getLogger(__name__)


class RedisEventStreamReader:
    def __init__(self, url: str | None = None) -> None:
        self._url = url or settings.REDIS_URL

    async def read_after(
        self, session_id: UUID, after_id: str, block_ms: int
    ) -> AsyncIterator[tuple[str, SSEEvent] | None]:
        client = aioredis.from_url(self._url, decode_responses=True)
        key = SessionEventStream.key(session_id)
        cursor = after_id or "$"
        try:
            if cursor == "$":
                tail = await client.xrevrange(key, count=1)
                cursor = tail[0][0] if tail else "0-0"
            while True:
                response = await client.xread({key: cursor}, block=block_ms, count=100)
                if not response:
                    yield None
                    continue
                for _stream, entries in response:
                    for entry_id, fields in entries:
                        cursor = entry_id
                        raw = fields.get("event")
                        if raw is None:
                            continue
                        try:
                            event = SSEEvent.model_validate_json(raw)
                        except ValueError:
                            logger.warning("dropping malformed event %s", entry_id)
                            continue
                        yield entry_id, event
        finally:
            await client.aclose()
