from __future__ import annotations

import json
from uuid import UUID

from django.db import connections
from sextans.contracts.memory import MemoryIndexRevision


class DjangoMemoryIndexReadRepository:
    """Read-only projection; every row is scoped again by the session use case."""

    def list(self, tenant_id: UUID, session_id: UUID) -> list[MemoryIndexRevision]:
        with connections["session"].cursor() as cursor:
            cursor.execute(
                """SELECT DISTINCT ON (index_id) * FROM mcp_memory.memory_index_revision
                WHERE tenant_id=%s AND session_id=%s ORDER BY index_id, version DESC""",
                [tenant_id, session_id],
            )
            names = [column[0] for column in cursor.description]
            return [self._revision(names, row) for row in cursor]

    @staticmethod
    def _revision(names, row) -> MemoryIndexRevision:
        values = dict(zip(names, row, strict=True))
        for field in ("tags", "record_refs"):
            if isinstance(values[field], str):
                values[field] = json.loads(values[field])
        return MemoryIndexRevision(**values)
