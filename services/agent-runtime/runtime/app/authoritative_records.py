from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

from psycopg_pool import AsyncConnectionPool

from runtime.app.presentation.model import DataReference, PresentationContext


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
