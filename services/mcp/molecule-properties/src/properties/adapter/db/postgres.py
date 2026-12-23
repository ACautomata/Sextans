from __future__ import annotations

import json
from uuid import UUID

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sextans_contracts import ArtifactCard, ValidationReport

from properties.application.properties.publication import MoleculePublication, PublicationConflict


class PostgresPublicationRepository:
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
            existing = await cursor.fetchone()
            if existing:
                if existing["input_hash"] != value.report.input_hash:
                    raise PublicationConflict("operation_id 已用于另一份输入")
                return await self._operation(conn, tenant_id, value.operation_id)
            await conn.execute(
                """INSERT INTO mcp_properties.publication (
                    id, tenant_id, operation_id, input, input_hash, status,
                    report, artifact_card, created_at
                ) VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s::jsonb, %s::jsonb, NOW())""",
                (
                    value.report.validation_id, tenant_id, value.operation_id,
                    json.dumps(value.report.input), value.report.input_hash,
                    value.report.status.value, json.dumps(value.report.model_dump(mode="json")),
                    json.dumps(value.card.model_dump(mode="json")) if value.card else None,
                ),
            )
        return value

    async def get_validation(self, tenant_id: UUID, validation_id: UUID) -> MoleculePublication | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT operation_id, report, artifact_card FROM mcp_properties.publication "
                "WHERE tenant_id = %s AND id = %s", (tenant_id, validation_id),
            )
            row = await cursor.fetchone()
        return self._row(row) if row else None

    async def _operation(self, conn, tenant_id: UUID, operation_id: str) -> MoleculePublication:
        cursor = await conn.execute(
            "SELECT operation_id, report, artifact_card FROM mcp_properties.publication "
            "WHERE tenant_id = %s AND operation_id = %s", (tenant_id, operation_id),
        )
        return self._row(await cursor.fetchone())

    @staticmethod
    def _row(row) -> MoleculePublication:
        return MoleculePublication(
            row["operation_id"], ValidationReport.model_validate(row["report"]),
            ArtifactCard.model_validate(row["artifact_card"]) if row["artifact_card"] else None,
        )
