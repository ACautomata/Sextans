from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from psycopg_pool import AsyncConnectionPool
from sextans.common import RawArchiveSerializer

from runtime.app.archive.model import ArchiveRecord
from runtime.app.archive.repository import RawObjectStore
from runtime.app.presentation.model import DataReference, PresentationContext, SourceToolResult
from runtime.app.skills.catalog import ToolCatalog


class RecordIdForm(StrEnum):
    """How a dataRef record id maps to the control-plane row key."""

    TOOL_CALL = "tool_call"
    ARTIFACT = "artifact"
    TASK = "task"


class LookupSlot(StrEnum):
    """One positional SQL parameter bound for an authoritative record lookup."""

    TENANT = "tenant"
    SESSION = "session"
    RECORD = "record"


@dataclass(frozen=True)
class AuthoritativeRecordLookup:
    """One authoritative record kind: its SQL query, record id form and parameter slots."""

    sql: str
    record_id_form: RecordIdForm
    slots: tuple[LookupSlot, ...]


class PostgresAuthoritativeRecordQuery:
    """Checks free-view data references against control-plane records of the research task.

    The tenant and research task (session) come from the presentation context, so a
    reference only resolves inside the caller's tenant and current task. Query records
    are successful tool calls, artifacts are session artifacts, and hot-note, team
    board, memory index, activity timeline, review and validation references use the
    task id itself. This is a read-only outer adapter over the control plane's session
    schema, the same database the raw archive uses.
    """

    _LOOKUPS: dict[str, AuthoritativeRecordLookup] = {
        "query_record": AuthoritativeRecordLookup(
            sql=(
                "SELECT 1 FROM tool_call WHERE tenant_id = %s AND session_id = %s "
                "AND tool_call_id = %s AND status = 'success' LIMIT 1"
            ),
            record_id_form=RecordIdForm.TOOL_CALL,
            slots=(LookupSlot.TENANT, LookupSlot.SESSION, LookupSlot.RECORD),
        ),
        "artifact": AuthoritativeRecordLookup(
            sql=(
                "SELECT 1 FROM artifact WHERE tenant_id = %s AND session_id = %s "
                "AND id = %s LIMIT 1"
            ),
            record_id_form=RecordIdForm.ARTIFACT,
            slots=(LookupSlot.TENANT, LookupSlot.SESSION, LookupSlot.RECORD),
        ),
        "hot_note": AuthoritativeRecordLookup(
            sql=(
                "SELECT 1 FROM mcp_memory.hot_note_current "
                "WHERE tenant_id = %s AND session_id = %s LIMIT 1"
            ),
            record_id_form=RecordIdForm.TASK,
            slots=(LookupSlot.TENANT, LookupSlot.SESSION),
        ),
        "team_board": AuthoritativeRecordLookup(
            sql="SELECT 1 FROM session WHERE tenant_id = %s AND id = %s LIMIT 1",
            record_id_form=RecordIdForm.TASK,
            slots=(LookupSlot.TENANT, LookupSlot.SESSION),
        ),
        "memory_index": AuthoritativeRecordLookup(
            sql=(
                "SELECT 1 FROM mcp_memory.memory_index_revision "
                "WHERE tenant_id = %s AND session_id = %s LIMIT 1"
            ),
            record_id_form=RecordIdForm.TASK,
            slots=(LookupSlot.TENANT, LookupSlot.SESSION),
        ),
        "activity_timeline": AuthoritativeRecordLookup(
            sql="SELECT 1 FROM session WHERE tenant_id = %s AND id = %s LIMIT 1",
            record_id_form=RecordIdForm.TASK,
            slots=(LookupSlot.TENANT, LookupSlot.SESSION),
        ),
        "review_record": AuthoritativeRecordLookup(
            sql=(
                "SELECT 1 FROM tool_call WHERE tenant_id = %s AND session_id = %s "
                "AND review_result IS NOT NULL LIMIT 1"
            ),
            record_id_form=RecordIdForm.TASK,
            slots=(LookupSlot.TENANT, LookupSlot.SESSION),
        ),
        "validation_report": AuthoritativeRecordLookup(
            sql=(
                "SELECT 1 FROM artifact WHERE tenant_id = %s AND session_id = %s "
                "UNION ALL "
                "SELECT 1 FROM tool_call WHERE tenant_id = %s AND session_id = %s "
                "AND status = 'success' AND output ? 'validation' LIMIT 1"
            ),
            record_id_form=RecordIdForm.TASK,
            slots=(
                LookupSlot.TENANT,
                LookupSlot.SESSION,
                LookupSlot.TENANT,
                LookupSlot.SESSION,
            ),
        ),
    }

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def exists(self, reference: DataReference, context: PresentationContext) -> bool:
        if not reference.is_valid:
            return False
        lookup = self._LOOKUPS.get(reference.kind)
        if lookup is None:
            return False
        try:
            tenant_id = UUID(context.tenant_id)
            session_id = UUID(context.session_id)
        except (AttributeError, TypeError, ValueError):
            return False
        parameters = self._parameters(lookup, reference.record_id, tenant_id, session_id)
        if parameters is None:
            return False
        async with self._pool.connection() as connection:
            cursor = await connection.execute(lookup.sql, parameters)
            row = await cursor.fetchone()
        return row is not None

    def _parameters(
        self,
        lookup: AuthoritativeRecordLookup,
        record_id: str,
        tenant_id: UUID,
        session_id: UUID,
    ) -> tuple[Any, ...] | None:
        if lookup.record_id_form is RecordIdForm.TOOL_CALL:
            record_value: Any = record_id
        else:
            try:
                record_value = UUID(record_id)
            except ValueError:
                return None
        if lookup.record_id_form is RecordIdForm.TASK and record_value != session_id:
            return None
        values: dict[LookupSlot, Any] = {
            LookupSlot.TENANT: tenant_id,
            LookupSlot.SESSION: session_id,
            LookupSlot.RECORD: record_value,
        }
        return tuple(values[slot] for slot in lookup.slots)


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
