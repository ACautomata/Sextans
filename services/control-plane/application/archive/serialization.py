from __future__ import annotations

from typing import Any

from sextans_common import RawArchiveSerializer as CanonicalSerializer

from application.archive.exceptions import RawRecordIntegrityError


class RawArchiveSerializer:
    @staticmethod
    def serialize(payload: Any) -> str:
        return CanonicalSerializer.serialize(payload).text

    @staticmethod
    def decode(raw: bytes) -> Any:
        try:
            return CanonicalSerializer.decode(raw)
        except ValueError as exc:
            raise RawRecordIntegrityError(str(exc)) from exc

    @staticmethod
    def verify(expected_sha256: str, raw: bytes) -> None:
        try:
            CanonicalSerializer.verify(expected_sha256, raw)
        except ValueError as exc:
            raise RawRecordIntegrityError(str(exc)) from exc
