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


class RawArchiveSerializer:
    """Canonical JSON bytes shared by the writer, reader and hash verifier."""

    @staticmethod
    def serialize(payload: Any) -> SerializedArchivePayload:
        text = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        data = text.encode("utf-8")
        return SerializedArchivePayload(text, data, hashlib.sha256(data).hexdigest())

    @staticmethod
    def decode(raw: bytes) -> Any:
        try:
            return json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("archive payload is not valid UTF-8 JSON") from exc

    @staticmethod
    def verify(expected_sha256: str, raw: bytes) -> None:
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise ValueError("archive payload failed SHA-256 verification")


__all__ = ["RawArchiveSerializer", "SerializedArchivePayload"]
