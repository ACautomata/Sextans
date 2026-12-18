from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from formulation.application.formulation.model import Formulation, FormulationRule

RULE_COLUMNS = (
    "id, tenant_id, rule_key, description, expression, severity, active, created_at"
)
FORMULATION_COLUMNS = "id, tenant_id, name, components, spec, source, created_at"

LIST_ACTIVE_RULES_SQL = f"""
SELECT {RULE_COLUMNS}
FROM mcp_formulation.rule
WHERE tenant_id = %s AND active
ORDER BY rule_key
"""

LIST_FORMULATIONS_SQL = f"""
SELECT {FORMULATION_COLUMNS}
FROM mcp_formulation.formulation
WHERE tenant_id = %s
ORDER BY name, id
"""

UPSERT_RULE_SQL = """
INSERT INTO mcp_formulation.rule (
    id, tenant_id, rule_key, description, expression, severity, active, created_at
) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s)
ON CONFLICT (tenant_id, rule_key) DO UPDATE
SET description = EXCLUDED.description,
    expression = EXCLUDED.expression,
    severity = EXCLUDED.severity,
    active = EXCLUDED.active
"""

UPSERT_FORMULATION_SQL = """
INSERT INTO mcp_formulation.formulation (
    id, tenant_id, name, components, spec, source, created_at
) VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)
ON CONFLICT (id) DO UPDATE
SET name = EXCLUDED.name,
    components = EXCLUDED.components,
    spec = EXCLUDED.spec,
    source = EXCLUDED.source
"""


class PostgresFormulationRepository:
    """PostgreSQL adapter owning the mcp_formulation schema."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, conninfo: str) -> PostgresFormulationRepository:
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

    async def list_active_rules(self, tenant_id: UUID) -> list[FormulationRule]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(LIST_ACTIVE_RULES_SQL, (tenant_id,))
            rows = await cursor.fetchall()
        return [FormulationRule.from_row(row) for row in rows]

    async def list_formulations(self, tenant_id: UUID) -> list[Formulation]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(LIST_FORMULATIONS_SQL, (tenant_id,))
            rows = await cursor.fetchall()
        return [Formulation.from_row(row) for row in rows]

    async def upsert_rules(
        self, tenant_id: UUID, rules: Sequence[FormulationRule]
    ) -> int:
        async with self._pool.connection() as conn, conn.transaction():
            for rule in rules:
                await conn.execute(
                    UPSERT_RULE_SQL,
                    (
                        rule.id,
                        tenant_id,
                        rule.rule_key,
                        rule.description,
                        self._json(rule.expression),
                        rule.severity.value,
                        rule.active,
                        rule.created_at,
                    ),
                )
        return len(rules)

    async def upsert_formulations(
        self, tenant_id: UUID, formulations: Sequence[Formulation]
    ) -> int:
        async with self._pool.connection() as conn, conn.transaction():
            for formulation in formulations:
                await conn.execute(
                    UPSERT_FORMULATION_SQL,
                    (
                        formulation.id,
                        tenant_id,
                        formulation.name,
                        self._json(
                            [
                                component.model_dump(mode="json")
                                for component in formulation.components
                            ]
                        ),
                        self._json(formulation.spec),
                        formulation.source,
                        formulation.created_at,
                    ),
                )
        return len(formulations)

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)
