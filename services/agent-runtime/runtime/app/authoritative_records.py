from __future__ import annotations

from typing import Any, Protocol
from uuid import UUID

from psycopg_pool import AsyncConnectionPool
from sextans.common import RawArchiveSerializer

from runtime.app.archive.model import ArchiveRecord
from runtime.app.archive.repository import RawObjectStore
from runtime.app.presentation.model import PresentationContext, SourceToolResult
from runtime.app.skills.catalog import ToolCatalog


class ArchiveRecordLister(Protocol):
    """Read-only port listing archived records for one research task session."""

    async def list_records(self, session_id: UUID) -> list[ArchiveRecord]: ...


class SourceToolResultDecoder:
    """Decodes archived tool.result payloads into validated MCP source evidence."""

    def __init__(self, catalog: ToolCatalog | None = None) -> None:
        self._catalog = catalog or ToolCatalog.default()

    def from_payload(self, tool_call_id: str, payload: Any) -> SourceToolResult | None:
        if not isinstance(payload, dict) or payload.get("tool_call_id") != tool_call_id:
            return None
        tool_name = str(payload.get("tool_name") or "")
        if not self._catalog.is_mcp_tool(tool_name):
            return None
        output = payload.get("output")
        truncated = self._is_truncated(output, payload.get("message"))
        return SourceToolResult(
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            found=True,
            complete=payload.get("status") == "success",
            truncated=truncated,
            output=output,
        )

    def _is_truncated(self, output: Any, message: Any) -> bool:
        if isinstance(output, dict) and output.get("truncated") is True:
            return True
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str) and '"truncated": true' in content:
                return True
        return False


class ArchiveListSourceToolResultReader:
    """Reads MCP source results from an archive lister (raw archive read-only seam)."""

    def __init__(self, archive: ArchiveRecordLister, catalog: ToolCatalog | None = None) -> None:
        self._archive = archive
        self._decoder = SourceToolResultDecoder(catalog)

    async def read(self, tool_call_id: str, context: PresentationContext) -> SourceToolResult:
        missing = SourceToolResult(tool_call_id=tool_call_id, found=False)
        try:
            session_uuid = UUID(context.session_id)
        except (AttributeError, TypeError, ValueError):
            return missing
        records = await self._archive.list_records(session_uuid)
        for record in reversed(records):
            if record.kind != "tool.result" or record.integrity != "complete":
                continue
            if str(record.actor.tenant_id) != str(context.tenant_id):
                continue
            if str(record.actor.session_id) != str(context.session_id):
                continue
            result = self._decoder.from_payload(tool_call_id, record.payload)
            if result is not None:
                return result
        return missing


class PostgresSourceToolResultReader:
    """Read-only Postgres + MinIO lookup of complete, hash-verified MCP source results."""

    _QUERY = """
        SELECT object_key, sha256, integrity
        FROM raw_archive_record
        WHERE session_id = %s AND tenant_id = %s AND correlation_id = %s
          AND kind = 'tool.result' AND complete = TRUE AND completed_at IS NOT NULL
        ORDER BY sequence DESC
    """

    def __init__(
        self,
        pool: AsyncConnectionPool,
        objects: RawObjectStore,
        catalog: ToolCatalog | None = None,
    ) -> None:
        self._pool = pool
        self._objects = objects
        self._decoder = SourceToolResultDecoder(catalog)

    async def read(self, tool_call_id: str, context: PresentationContext) -> SourceToolResult:
        missing = SourceToolResult(tool_call_id=tool_call_id, found=False)
        try:
            tenant_uuid = UUID(context.tenant_id)
            session_uuid = UUID(context.session_id)
        except (AttributeError, TypeError, ValueError):
            return missing
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                self._QUERY, (session_uuid, tenant_uuid, tool_call_id)
            )
            rows = await cursor.fetchall()
        for object_key, sha256, integrity in rows:
            if integrity != "complete":
                continue
            raw = await self._objects.get(object_key)
            RawArchiveSerializer.verify(sha256, raw)
            result = self._decoder.from_payload(tool_call_id, RawArchiveSerializer.decode(raw))
            if result is not None:
                return result
        return missing
