from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import UUID

from application.audit.model import AUDIT_OUTCOMES, AuditError, AuditQuery


class InvalidAuditLogQuery(Exception):
    """Raised when the admin audit-log query string carries invalid values."""


class AdminAuditLogQueryParser:
    """Translates the admin audit-log HTTP query string into an ``AuditQuery``."""

    def parse(self, params: Mapping[str, str]) -> AuditQuery:
        outcome = params.get("outcome")
        if outcome is not None and outcome not in AUDIT_OUTCOMES:
            raise InvalidAuditLogQuery("结果筛选值无效")
        try:
            return AuditQuery(
                action=params.get("action"),
                resource_type=params.get("resource_type"),
                resource_id=self._parse_uuid(params.get("resource_id")),
                outcome=outcome,
                created_from=self._parse_time("开始时间", params.get("from")),
                created_to=self._parse_time("结束时间", params.get("to")),
                limit=self._parse_integer("每页条数", params.get("limit"), default=50),
                offset=self._parse_integer("偏移量", params.get("offset"), default=0),
            )
        except AuditError as error:
            raise InvalidAuditLogQuery("开始时间不能晚于结束时间") from error

    def _parse_uuid(self, raw: str | None) -> UUID | None:
        if not raw:
            return None
        try:
            return UUID(raw)
        except ValueError as error:
            raise InvalidAuditLogQuery("资源编号格式无效") from error

    def _parse_time(self, name: str, raw: str | None) -> datetime | None:
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError as error:
            raise InvalidAuditLogQuery(f"{name}格式无效") from error
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed

    def _parse_integer(self, name: str, raw: str | None, *, default: int) -> int:
        if raw is None:
            return default
        try:
            return int(raw)
        except ValueError as error:
            raise InvalidAuditLogQuery(f"{name}格式无效") from error
