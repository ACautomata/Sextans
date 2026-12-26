from __future__ import annotations

from typing import Any

from sextans.common import RawArchiveSerializer as CanonicalSerializer

from application.archive.exceptions import RawRecordIntegrityError


class ArchiveEnvelopeSerializer:
    def serialize(self, payload: Any) -> str:
        return CanonicalSerializer.serialize(payload).text

    def decode(self, raw: bytes) -> Any:
        try:
            return CanonicalSerializer.decode(raw)
        except ValueError as exc:
            raise RawRecordIntegrityError(str(exc)) from exc

    def verify(self, expected_sha256: str, raw: bytes) -> None:
        try:
            CanonicalSerializer.verify(expected_sha256, raw)
        except ValueError as exc:
            raise RawRecordIntegrityError(str(exc)) from exc


RawArchiveSerializer = ArchiveEnvelopeSerializer()
