from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from compound.application.compound.model import Compound, CompoundSearchCriteria

SELECT_COLUMNS = (
    "id, tenant_id, name, cas_number, smiles, molecular_formula, "
    "molecular_weight, properties, source, created_at"
)

SEARCH_SQL = f"""
SELECT {SELECT_COLUMNS}
FROM mcp_compound.compound
WHERE tenant_id = %s
  AND (
    name ILIKE %s ESCAPE '\\'
    OR cas_number ILIKE %s ESCAPE '\\'
    OR smiles ILIKE %s ESCAPE '\\'
    OR molecular_formula ILIKE %s ESCAPE '\\'
    OR id::text = %s
  )
ORDER BY name, id
LIMIT 1000
"""

GET_SQL = f"""
SELECT {SELECT_COLUMNS}
FROM mcp_compound.compound
WHERE tenant_id = %s AND id = %s
"""

INSERT_SQL = """
INSERT INTO mcp_compound.compound (
    id, tenant_id, name, cas_number, smiles, molecular_formula,
    molecular_weight, properties, source, created_at
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
"""

UPDATE_SQL = """
UPDATE mcp_compound.compound
SET name = %s,
    cas_number = %s,
    smiles = %s,
    molecular_formula = %s,
    molecular_weight = %s,
    properties = %s::jsonb,
    source = %s
WHERE tenant_id = %s AND id = %s
"""


class PostgresCompoundRepository:
    """PostgreSQL adapter owning the mcp_compound schema."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, conninfo: str) -> PostgresCompoundRepository:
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

    @staticmethod
    def _like_pattern(query: str) -> str:
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    async def search(
        self, tenant_id: UUID, criteria: CompoundSearchCriteria
    ) -> list[Compound]:
        pattern = self._like_pattern(criteria.query)
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                SEARCH_SQL,
                (tenant_id, pattern, pattern, pattern, pattern, criteria.query.casefold()),
            )
            rows = await cursor.fetchall()
        return [Compound.from_row(row) for row in rows]

    async def get(self, tenant_id: UUID, compound_id: UUID) -> Compound | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(GET_SQL, (tenant_id, compound_id))
            row = await cursor.fetchone()
        return Compound.from_row(row) if row is not None else None

    async def upsert_many(self, tenant_id: UUID, compounds: Sequence[Compound]) -> int:
        async with self._pool.connection() as conn, conn.transaction():
            for compound in compounds:
                existing_id = await self._find_existing_id(conn, tenant_id, compound)
                if existing_id is None:
                    await conn.execute(
                        INSERT_SQL,
                        (
                            compound.id,
                            tenant_id,
                            compound.name,
                            compound.cas_number,
                            compound.smiles,
                            compound.molecular_formula,
                            compound.molecular_weight,
                            self._json(compound.properties),
                            compound.source,
                            compound.created_at,
                        ),
                    )
                else:
                    await conn.execute(
                        UPDATE_SQL,
                        (
                            compound.name,
                            compound.cas_number,
                            compound.smiles,
                            compound.molecular_formula,
                            compound.molecular_weight,
                            self._json(compound.properties),
                            compound.source,
                            tenant_id,
                            existing_id,
                        ),
                    )
        return len(compounds)

    @staticmethod
    def _json(properties: dict[str, Any]) -> str:
        return json.dumps(properties, ensure_ascii=False)

    async def _find_existing_id(
        self, conn: Any, tenant_id: UUID, compound: Compound
    ) -> UUID | None:
        if compound.cas_number:
            cursor = await conn.execute(
                "SELECT id FROM mcp_compound.compound "
                "WHERE tenant_id = %s AND cas_number = %s LIMIT 1",
                (tenant_id, compound.cas_number),
            )
        else:
            cursor = await conn.execute(
                "SELECT id FROM mcp_compound.compound "
                "WHERE tenant_id = %s AND name = %s AND cas_number IS NULL LIMIT 1",
                (tenant_id, compound.name),
            )
        row = await cursor.fetchone()
        return row["id"] if row is not None else None
