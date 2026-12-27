from __future__ import annotations

import os
import time
import uuid


class Uuid7Generator:
    """Generates time-ordered UUIDv7 values (RFC 9562)."""

    def new(self) -> uuid.UUID:
        timestamp_ms = int(time.time() * 1000)
        rand = int.from_bytes(os.urandom(10), "big")
        value = (timestamp_ms & ((1 << 48) - 1)) << 80
        value |= 0x7 << 76
        value |= ((rand >> 62) & 0xFFF) << 64
        value |= 0x2 << 62
        value |= rand & ((1 << 62) - 1)
        return uuid.UUID(int=value)


Uuid7 = Uuid7Generator()
