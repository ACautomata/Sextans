from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import UUID

from application.audit.model import AUDIT_OUTCOMES, AuditQuery


class InvalidAuditLogQuery(Exception):
    """Raised when the admin audit-log query string carries invalid values."""


class AdminAuditLogQueryParser:
    """Translates the admin audit-log HTTP query string into an ``AuditQuery``."""

    @classmethod
    def parse(cls, params: Mapping[str, str]) -> AuditQuery:
        outcome = params.get("outcome")
        if outcome is not None and outcome not in AUDIT_OUTCOMES:
            raise InvalidAuditLogQuery("invalid outcome")
        created_from = cls._parse_time("from", params.get("from"))
        created_to = cls._parse_time("to", params.get("to"))
        if created_from is not None and created_to is not None and created_from > created_to:
            raise InvalidAuditLogQuery("from must not be after to")
        return AuditQuery(
            action=params.get("action"),
            resource_type=params.get("resource_type"),
            resource_id=cls._parse_uuid(params.get("resource_id")),
            outcome=outcome,
            created_from=created_from,
            created_to=created_to,
            limit=cls._parse_integer("limit", params.get("limit"), default=50),
            offset=cls._parse_integer("offset", params.get("offset"), default=0),
        )

    @staticmethod
    def _parse_uuid(raw: str | None) -> UUID | None:
        if not raw:
            return None
        try:
            return UUID(raw)
        except ValueError as error:
            raise InvalidAuditLogQuery("invalid resource_id") from error

    @staticmethod
    def _parse_time(name: str, raw: str | None) -> datetime | None:
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError as error:
            raise InvalidAuditLogQuery(f"invalid {name}") from error
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed

    @staticmethod
    def _parse_integer(name: str, raw: str | None, *, default: int) -> int:
        if raw is None:
            return default
        try:
            return int(raw)
        except ValueError as error:
            raise InvalidAuditLogQuery(f"invalid {name}") from error
