from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from planning.application.reporting.model import (
    ReportPublicationRecord,
    ReportSubmissionRecord,
    SearchCriteria,
    SearchPage,
)

_SUBMISSION_COLUMNS = (
    "id, tenant_id, session_id, user_id, tool_call_id, operation_id, report_id, "
    "payload, input_hash, reason"
)

_PUBLICATION_COLUMNS = (
    "artifact_id, report_id, submission_id, tenant_id, session_id, user_id, title, goal, "
    "card, payload"
)

_INSERT_SUBMISSION_SQL = (
    "INSERT INTO mcp_planning.report_submission ("
    "id, tenant_id, session_id, user_id, tool_call_id, operation_id, report_id, "
    "payload, input_hash, reason"
    ") VALUES ("
    "%(id)s, %(tenant_id)s, %(session_id)s, %(user_id)s, %(tool_call_id)s, "
    "%(operation_id)s, %(report_id)s, %(payload)s, %(input_hash)s, %(reason)s)"
)

_INSERT_PUBLICATION_SQL = (
    "INSERT INTO mcp_planning.report_publication ("
    "artifact_id, report_id, submission_id, tenant_id, session_id, user_id, title, goal, "
    "card, payload"
    ") VALUES ("
    "%(artifact_id)s, %(report_id)s, %(submission_id)s, %(tenant_id)s, %(session_id)s, "
    "%(user_id)s, %(title)s, %(goal)s, %(card)s, %(payload)s)"
)


class ReportRowCodec:
    def submission(self, row: Mapping[str, Any]) -> ReportSubmissionRecord:
        return ReportSubmissionRecord(
            submission_id=str(row["id"]),
            tenant_id=str(row["tenant_id"]),
            session_id=str(row["session_id"]),
            user_id=str(row["user_id"]),
            tool_call_id=row.get("tool_call_id"),
            operation_id=row.get("operation_id"),
            report_id=str(row["report_id"]),
            payload=dict(row.get("payload") or {}),
            input_hash=str(row["input_hash"]),
            reason=str(row["reason"]),
        )

    def publication(self, row: Mapping[str, Any]) -> ReportPublicationRecord:
        return ReportPublicationRecord(
            artifact_id=str(row["artifact_id"]),
            report_id=str(row["report_id"]),
            submission_id=str(row["submission_id"]),
            tenant_id=str(row["tenant_id"]),
            session_id=str(row["session_id"]),
            user_id=str(row["user_id"]),
            title=str(row["title"]),
            goal=str(row["goal"]),
            card=dict(row.get("card") or {}),
            payload=dict(row.get("payload") or {}),
        )

    def search_item(self, row: Mapping[str, Any]) -> dict[str, Any]:
        card = dict(row.get("card") or {})
        created = row.get("created_at")
        created_at = created.isoformat() if isinstance(created, datetime) else str(created or "")
        return {
            "report_id": str(row["report_id"]),
            "artifact_id": str(row["artifact_id"]),
            "title": str(row["title"]),
            "goal": str(row["goal"]),
            "created_at": created_at,
            "artifact_card": card,
        }


_row_codec = ReportRowCodec()


class PostgresReportTransaction:
    def __init__(self, conn: AsyncConnection[dict[str, Any]]) -> None:
        self._conn = conn

    async def find_submission_by_operation(
        self, tenant_id: str, operation_id: str | None
    ) -> ReportSubmissionRecord | None:
        if operation_id is None:
            return None
        cursor = await self._conn.execute(
            f"SELECT {_SUBMISSION_COLUMNS} FROM mcp_planning.report_submission "
            "WHERE tenant_id = %(tenant_id)s::uuid AND operation_id = %(operation_id)s "
            "ORDER BY created_at ASC LIMIT 1",
            {"tenant_id": str(tenant_id), "operation_id": operation_id},
        )
        row = await cursor.fetchone()
        return _row_codec.submission(row) if row is not None else None

    async def find_publication_by_submission(
        self, submission_id: str
    ) -> ReportPublicationRecord | None:
        cursor = await self._conn.execute(
            f"SELECT {_PUBLICATION_COLUMNS} FROM mcp_planning.report_publication "
            "WHERE submission_id = %(sid)s::uuid LIMIT 1",
            {"sid": str(submission_id)},
        )
        row = await cursor.fetchone()
        return _row_codec.publication(row) if row is not None else None

    async def insert_submission(self, submission: ReportSubmissionRecord) -> None:
        await self._conn.execute(
            _INSERT_SUBMISSION_SQL,
            {
                "id": submission.submission_id,
                "tenant_id": submission.tenant_id,
                "session_id": submission.session_id,
                "user_id": submission.user_id,
                "tool_call_id": submission.tool_call_id,
                "operation_id": submission.operation_id,
                "report_id": submission.report_id,
                "payload": Jsonb(submission.payload),
                "input_hash": submission.input_hash,
                "reason": submission.reason,
            },
        )

    async def insert_publication(self, publication: ReportPublicationRecord) -> None:
        await self._conn.execute(
            _INSERT_PUBLICATION_SQL,
            {
                "artifact_id": publication.artifact_id,
                "report_id": publication.report_id,
                "submission_id": publication.submission_id,
                "tenant_id": publication.tenant_id,
                "session_id": publication.session_id,
                "user_id": publication.user_id,
                "title": publication.title,
                "goal": publication.goal,
                "card": Jsonb(publication.card),
                "payload": Jsonb(publication.payload),
            },
        )


class PostgresReportRepository:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    @property
    def pool(self) -> AsyncConnectionPool:
        return self._pool

    @asynccontextmanager
    async def transaction(
        self, tenant_id: str, lock_key: str
    ) -> AsyncIterator[PostgresReportTransaction]:
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%(lock_key)s, 0))",
                {"lock_key": lock_key},
            )
            yield PostgresReportTransaction(conn)

    async def search_publications(self, tenant_id: str, criteria: SearchCriteria) -> SearchPage:
        conditions = ["tenant_id = %(tenant_id)s::uuid"]
        params: dict[str, Any] = {
            "tenant_id": str(tenant_id),
            "limit": criteria.limit,
            "offset": criteria.offset,
        }
        if criteria.artifact_id is not None and str(criteria.artifact_id).strip():
            try:
                artifact_uuid = UUID(str(criteria.artifact_id).strip())
            except ValueError:
                return SearchPage(items=[], total=0)
            conditions.append("artifact_id = %(artifact_id)s::uuid")
            params["artifact_id"] = str(artifact_uuid)
        pattern = criteria.pattern()
        if pattern is not None:
            conditions.append("(title ILIKE %(pattern)s OR goal ILIKE %(pattern)s)")
            params["pattern"] = pattern
        where = " AND ".join(conditions)
        query = (
            "SELECT artifact_id::text AS artifact_id, report_id::text AS report_id, "
            "title, goal, card, created_at, "
            "COUNT(*) OVER() AS total_count "
            f"FROM mcp_planning.report_publication WHERE {where} "
            "ORDER BY created_at DESC, artifact_id DESC "
            "LIMIT %(limit)s OFFSET %(offset)s"
        )
        async with self._pool.connection() as conn:
            cursor = await conn.execute(query, params)
            rows = await cursor.fetchall()
        items = [_row_codec.search_item(row) for row in rows]
        total = int(rows[0]["total_count"]) if rows else 0
        return SearchPage(items=items, total=total)

    @classmethod
    async def connect(cls, conninfo: str) -> PostgresReportRepository:
        pool = AsyncConnectionPool(
            conninfo=conninfo,
            open=False,
            min_size=1,
            max_size=12,
            kwargs={"row_factory": dict_row},
        )
        await pool.open()
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()
