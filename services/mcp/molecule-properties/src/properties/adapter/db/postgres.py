from __future__ import annotations

import json
from uuid import UUID

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sextans.contracts import ArtifactCard, ValidationReport

from properties.application.properties.publication import MoleculePublication, PublicationConflict


class PostgresPublicationRepository:
    """Serialize one operation locally, then commit its report and card together."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, conninfo: str) -> PostgresPublicationRepository:
        pool = AsyncConnectionPool(conninfo=conninfo, open=False, kwargs={"row_factory": dict_row})
        await pool.open()
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()

    async def publish(self, tenant_id: UUID, value: MoleculePublication) -> MoleculePublication:
        async with self._pool.connection() as conn, conn.transaction():
            cursor = await conn.execute(
                "SELECT input_hash FROM mcp_properties.publication "
                "WHERE tenant_id = %s AND operation_id = %s FOR UPDATE",
                (tenant_id, value.operation_id),
            )
            claimed = await cursor.fetchone()
            if claimed is None:
                await self._claim_operation(conn, tenant_id, value)
            cursor = await conn.execute(
                "SELECT input_hash, report, artifact_card FROM mcp_properties.publication "
                "WHERE tenant_id = %s AND operation_id = %s FOR UPDATE",
                (tenant_id, value.operation_id),
            )
            existing = await cursor.fetchone()
            if existing["input_hash"] != value.report.input_hash:
                raise PublicationConflict("operation_id 已用于另一份输入")
            if existing["report"] is None:
                await conn.execute(
                    """UPDATE mcp_properties.publication SET
                        id = %s, status = %s, report = %s::jsonb,
                        artifact_card = %s::jsonb, created_at = NOW()
                    WHERE tenant_id = %s AND operation_id = %s""",
                    (
                        value.report.validation_id,
                        value.report.status.value,
                        json.dumps(value.report.model_dump(mode="json")),
                        json.dumps(value.card.model_dump(mode="json")) if value.card else None,
                        tenant_id,
                        value.operation_id,
                    ),
                )
                return value
            return self._row({**existing, "operation_id": value.operation_id})

    @staticmethod
    async def _claim_operation(conn, tenant_id: UUID, value: MoleculePublication) -> None:
        # Insert-before-lock closes the SELECT-then-INSERT race. Concurrent
        # duplicates wait here, then read the winner's committed outcome.
        await conn.execute(
            """INSERT INTO mcp_properties.publication (
                id, tenant_id, operation_id, input, input_hash, status,
                report, artifact_card, created_at
            ) VALUES (%s, %s, %s, %s::jsonb, %s, %s, NULL, NULL, NOW())
            ON CONFLICT (tenant_id, operation_id) DO NOTHING""",
            (
                "00000000-0000-7000-8000-000000000000",
                tenant_id,
                value.operation_id,
                json.dumps(value.report.input),
                value.report.input_hash,
                "pending",
            ),
        )

    async def get_validation(
        self, tenant_id: UUID, validation_id: UUID
    ) -> MoleculePublication | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT operation_id, report, artifact_card FROM mcp_properties.publication "
                "WHERE tenant_id = %s AND id = %s",
                (tenant_id, validation_id),
            )
            row = await cursor.fetchone()
        return self._row(row) if row and row["report"] is not None else None

    @staticmethod
    def _row(row) -> MoleculePublication:
        return MoleculePublication(
            row["operation_id"],
            ValidationReport.model_validate(row["report"]),
            ArtifactCard.model_validate(row["artifact_card"]) if row["artifact_card"] else None,
        )
