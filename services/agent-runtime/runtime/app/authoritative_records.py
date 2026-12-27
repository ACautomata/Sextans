from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg_pool import AsyncConnectionPool

from runtime.app.presentation.model import DataReference, PresentationContext

TASK_SCOPED_KINDS = frozenset(
    {
        "hot_note",
        "team_board",
        "memory_index",
        "activity_timeline",
        "review_record",
        "validation_report",
    }
)


class PostgresAuthoritativeRecordQuery:
    """Checks free-view data references against control-plane records of the research task.

    The tenant and research task (session) come from the presentation context, so a
    reference only resolves inside the caller's tenant and current task. Query records
    are successful tool calls, artifacts are session artifacts, and hot-note and team
    board references use the task id itself. This is a read-only outer adapter over
    the control plane's session schema, the same database the raw archive uses.
    """

    _QUERIES: dict[str, str] = {
        "query_record": (
            "SELECT 1 FROM tool_call WHERE tenant_id = %s AND session_id = %s "
            "AND tool_call_id = %s AND status = 'success' LIMIT 1"
        ),
        "artifact": (
            "SELECT 1 FROM artifact WHERE tenant_id = %s AND session_id = %s "
            "AND id = %s LIMIT 1"
        ),
        "hot_note": (
            "SELECT 1 FROM mcp_memory.hot_note_current "
            "WHERE tenant_id = %s AND session_id = %s LIMIT 1"
        ),
        "team_board": "SELECT 1 FROM session WHERE tenant_id = %s AND id = %s LIMIT 1",
        "memory_index": (
            "SELECT 1 FROM mcp_memory.memory_index_revision "
            "WHERE tenant_id = %s AND session_id = %s LIMIT 1"
        ),
        "activity_timeline": "SELECT 1 FROM session WHERE tenant_id = %s AND id = %s LIMIT 1",
        "review_record": (
            "SELECT 1 FROM tool_call WHERE tenant_id = %s AND session_id = %s "
            "AND review_result IS NOT NULL LIMIT 1"
        ),
        "validation_report": (
            "SELECT 1 FROM artifact WHERE tenant_id = %s AND session_id = %s "
            "UNION ALL "
            "SELECT 1 FROM tool_call WHERE tenant_id = %s AND session_id = %s "
            "AND status = 'success' AND output ? 'validation' LIMIT 1"
        ),
    }

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def exists(self, reference: DataReference, context: PresentationContext) -> bool:
        if not reference.is_valid:
            return False
        query = self._QUERIES.get(reference.kind)
        if query is None:
            return False
        try:
            tenant_id = UUID(context.tenant_id)
            session_id = UUID(context.session_id)
        except (AttributeError, TypeError, ValueError):
            return False
        parameters = self._parameters(reference, tenant_id, session_id)
        if parameters is None:
            return False
        async with self._pool.connection() as connection:
            cursor = await connection.execute(query, parameters)
            row = await cursor.fetchone()
        return row is not None

    def _parameters(
        self, reference: DataReference, tenant_id: UUID, session_id: UUID
    ) -> tuple[Any, ...] | None:
        if reference.kind == "query_record":
            return (tenant_id, session_id, reference.record_id)
        if reference.kind == "artifact":
            try:
                artifact_id = UUID(reference.record_id)
            except ValueError:
                return None
            return (tenant_id, session_id, artifact_id)
        try:
            referenced_task = UUID(reference.record_id)
        except ValueError:
            return None
        if referenced_task != session_id:
            return None
        if reference.kind == "validation_report":
            return (tenant_id, session_id, tenant_id, session_id)
        return (tenant_id, session_id)
