from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg.rows import tuple_row
from psycopg_pool import AsyncConnectionPool

from runtime.app.review.ports import FormalSolveEvidence, TeamTaskReviewEvidence


class PostgresFormalSolveRecordSource:
    """Reads session.tool_call formal solve evidence using agent_runtime SELECT grant."""

    SQL = (
        "SELECT tool_call_id, mcp_server, status, review_result, input, output "
        "FROM session.tool_call "
        "WHERE tenant_id = %s AND session_id = %s AND tool_name = 'solve_model' "
        "AND mcp_server = 'numerics'"
    )

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def fetch_solve_records(self, tenant_id: str, session_id: str) -> FormalSolveEvidence:
        params = (UUID(str(tenant_id)), UUID(str(session_id)))
        async with (
            self._pool.connection() as connection,
            connection.cursor(row_factory=tuple_row) as cursor,
        ):
            await cursor.execute(self.SQL, params)
            rows = await cursor.fetchall()
        confirmed: list[dict[str, Any]] = []
        in_flight: set[str] = set()
        for tool_call_id, mcp_server, status, review_result, input_data, output in rows:
            if status == "pending":
                in_flight.add(str(tool_call_id))
            if self._is_confirmed(mcp_server, status, review_result, output):
                out = output if isinstance(output, dict) else {}
                run_id = out.get("run_id")
                confirmed.append(
                    {
                        "tool_call_id": str(tool_call_id),
                        "run_id": str(run_id) if run_id is not None else "",
                        "params": self._params(input_data, out),
                    }
                )
        return FormalSolveEvidence(
            confirmed_runs=tuple(confirmed),
            in_flight_tool_call_ids=frozenset(in_flight),
        )

    def _is_confirmed(self, mcp_server: Any, status: Any, review_result: Any, output: Any) -> bool:
        return (
            mcp_server == "numerics"
            and isinstance(review_result, str)
            and review_result != ""
            and review_result != "deny"
            and status == "success"
            and isinstance(output, dict)
            and not output.get("pending")
            and output.get("run_status") == "succeeded"
        )

    def _params(self, input_data: Any, output: dict[str, Any]) -> dict[str, Any]:
        if isinstance(input_data, dict) and isinstance(input_data.get("params"), dict):
            return input_data["params"]
        params = output.get("params")
        if isinstance(params, dict):
            return params
        return {}


class PostgresTeamTaskReviewSource:
    """Reads session.team_task and verified report artifacts for task review."""

    TASKS_SQL = (
        "SELECT id, record_refs, requires_numerical FROM session.team_task "
        "WHERE tenant_id = %s AND research_task_id = %s"
    )
    REPORTS_SQL = (
        "SELECT id FROM session.artifact "
        "WHERE tenant_id = %s AND artifact_type = 'experiment_planning_report' "
        "AND validation_state = 'verified'"
    )

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def fetch_team_task_evidence(
        self, tenant_id: str, session_id: str
    ) -> TeamTaskReviewEvidence:
        tenant_uuid = UUID(str(tenant_id))
        session_uuid = UUID(str(session_id))
        async with (
            self._pool.connection() as connection,
            connection.cursor(row_factory=tuple_row) as cursor,
        ):
            await cursor.execute(self.TASKS_SQL, (tenant_uuid, session_uuid))
            task_rows = await cursor.fetchall()
            await cursor.execute(self.REPORTS_SQL, (tenant_uuid,))
            report_rows = await cursor.fetchall()
        tasks = tuple(
            {
                "id": str(row_id),
                "task_id": str(row_id),
                "record_refs": list(refs) if isinstance(refs, list) else [],
                "requires_numerical": requires_flag,
            }
            for row_id, refs, requires_flag in task_rows
        )
        report_ids = frozenset(str(row[0]) for row in report_rows)
        return TeamTaskReviewEvidence(team_tasks=tasks, verified_report_ids=report_ids)
