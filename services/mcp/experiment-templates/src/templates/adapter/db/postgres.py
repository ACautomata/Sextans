from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from templates.application.template.model import ExperimentTemplate

TEMPLATE_COLUMNS = "id, tenant_id, name, description, body, version, active, created_at"

LIST_TEMPLATES_SQL = f"""
SELECT {TEMPLATE_COLUMNS}
FROM mcp_templates.template
WHERE tenant_id = %s
ORDER BY name, version
"""

GET_ACTIVE_TEMPLATE_SQL = f"""
SELECT {TEMPLATE_COLUMNS}
FROM mcp_templates.template
WHERE tenant_id = %s AND name = %s AND version = %s AND active
"""

GET_LATEST_ACTIVE_TEMPLATE_SQL = f"""
SELECT {TEMPLATE_COLUMNS}
FROM mcp_templates.template
WHERE tenant_id = %s AND name = %s AND active
ORDER BY version DESC
LIMIT 1
"""

UPSERT_TEMPLATE_SQL = """
INSERT INTO mcp_templates.template (
    id, tenant_id, name, description, body, version, active, created_at
) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s)
ON CONFLICT (tenant_id, name, version) DO UPDATE
SET description = EXCLUDED.description,
    body = EXCLUDED.body,
    active = EXCLUDED.active
"""


class PostgresTemplateRepository:
    """PostgreSQL adapter owning the mcp_templates schema."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, conninfo: str) -> PostgresTemplateRepository:
        pool = AsyncConnectionPool(
            conninfo=conninfo,
            open=False,
            kwargs={"row_factory": dict_row},
        )
        await pool.open()
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()

    async def ping(self) -> bool:
        async with self._pool.connection() as conn:
            await conn.execute("SELECT 1")
        return True

    async def list_templates(self, tenant_id: UUID) -> list[ExperimentTemplate]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(LIST_TEMPLATES_SQL, (tenant_id,))
            rows = await cursor.fetchall()
        return [ExperimentTemplate.from_row(row) for row in rows]

    async def get_active_template(
        self, tenant_id: UUID, name: str, version: int
    ) -> ExperimentTemplate | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(GET_ACTIVE_TEMPLATE_SQL, (tenant_id, name, version))
            row = await cursor.fetchone()
        return ExperimentTemplate.from_row(row) if row else None

    async def get_latest_active_template(
        self, tenant_id: UUID, name: str
    ) -> ExperimentTemplate | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(GET_LATEST_ACTIVE_TEMPLATE_SQL, (tenant_id, name))
            row = await cursor.fetchone()
        return ExperimentTemplate.from_row(row) if row else None

    async def upsert_templates(
        self, tenant_id: UUID, templates: Sequence[ExperimentTemplate]
    ) -> int:
        async with self._pool.connection() as conn, conn.transaction():
            for template in templates:
                await conn.execute(
                    UPSERT_TEMPLATE_SQL,
                    (
                        template.id,
                        tenant_id,
                        template.name,
                        template.description,
                        self._json(template.body),
                        template.version,
                        template.active,
                        template.created_at,
                    ),
                )
        return len(templates)

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)
