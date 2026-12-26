from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from django.db import connections
from sextans.contracts.memory import HotNoteRevision


class DjangoHotNoteReadRepository:
    """A read-only adapter over the memory-owned projection; never writes memory tables."""

    def current(self, tenant_id: UUID, session_id: UUID) -> HotNoteRevision | None:
        with connections["session"].cursor() as cursor:
            cursor.execute(
                "SELECT * FROM mcp_memory.hot_note_current WHERE tenant_id=%s AND session_id=%s",
                [tenant_id, session_id],
            )
            row = self._one(cursor)
        return HotNoteRevision(**row) if row else None

    def history(self, tenant_id: UUID, session_id: UUID, limit: int = 50) -> list[HotNoteRevision]:
        with connections["session"].cursor() as cursor:
            cursor.execute(
                "SELECT * FROM mcp_memory.hot_note_revision "
                "WHERE tenant_id=%s AND session_id=%s ORDER BY version DESC LIMIT %s",
                [tenant_id, session_id, limit],
            )
            return [HotNoteRevision(**row) for row in self._all(cursor)]

    @staticmethod
    def _decode(row: dict[str, Any]) -> dict[str, Any]:
        if isinstance(row.get("content"), str):
            row["content"] = json.loads(row["content"])
        return row

    @staticmethod
    def _one(cursor) -> dict | None:
        row = cursor.fetchone()
        return (
            DjangoHotNoteReadRepository._decode(
                dict(zip([column[0] for column in cursor.description], row, strict=True))
            )
            if row
            else None
        )

    @staticmethod
    def _all(cursor) -> list[dict]:
        names = [column[0] for column in cursor.description]
        return [
            DjangoHotNoteReadRepository._decode(dict(zip(names, row, strict=True)))
            for row in cursor.fetchall()
        ]
