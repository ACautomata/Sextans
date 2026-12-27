from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SerializedArchivePayload:
    text: str
    data: bytes
    sha256: str


class CanonicalArchiveSerializer:
    """Canonical JSON bytes shared by the writer, reader and hash verifier."""

    def serialize(self, payload: Any) -> SerializedArchivePayload:
        text = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        data = text.encode("utf-8")
        return SerializedArchivePayload(text, data, hashlib.sha256(data).hexdigest())

    def decode(self, raw: bytes) -> Any:
        try:
            return json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("archive payload is not valid UTF-8 JSON") from exc

    def verify(self, expected_sha256: str, raw: bytes) -> None:
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise ValueError("archive payload failed SHA-256 verification")


RawArchiveSerializer = CanonicalArchiveSerializer()

__all__ = ["RawArchiveSerializer", "SerializedArchivePayload"]
