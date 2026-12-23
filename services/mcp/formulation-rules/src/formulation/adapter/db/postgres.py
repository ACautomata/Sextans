from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sextans_contracts import ArtifactCard, ValidationReport

from formulation.application.formulation.model import Formulation, FormulationRule
from formulation.application.formulation.publication import Publication, PublicationConflict

RULE_COLUMNS = "id, tenant_id, rule_key, description, expression, severity, active, created_at"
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

    async def upsert_rules(self, tenant_id: UUID, rules: Sequence[FormulationRule]) -> int:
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

    async def publish(self, tenant_id: UUID, publication: Publication) -> Publication:
        card = publication.card
        report = publication.report
        async with self._pool.connection() as conn, conn.transaction():
            cursor = await conn.execute(
                "SELECT input_hash FROM mcp_formulation.publication "
                "WHERE tenant_id = %s AND operation_id = %s FOR UPDATE",
                (tenant_id, publication.operation_id),
            )
            claimed = await cursor.fetchone()
            if claimed is None:
                await self._claim_operation(conn, tenant_id, publication, report)
            cursor = await conn.execute(
                "SELECT input_hash, report, artifact_card "
                "FROM mcp_formulation.publication "
                "WHERE tenant_id = %s AND operation_id = %s FOR UPDATE",
                (tenant_id, publication.operation_id),
            )
            existing = await cursor.fetchone()
            if existing["input_hash"] != publication.report.input_hash:
                raise PublicationConflict("operation_id 已用于另一份配方输入")
            if existing["report"] is None:
                await conn.execute(
                    """UPDATE mcp_formulation.publication SET
                        id = %s, status = %s, report = %s::jsonb,
                        artifact_card = %s::jsonb, created_at = NOW()
                    WHERE tenant_id = %s AND operation_id = %s""",
                    (
                        report.validation_id,
                        report.status.value,
                        self._json(report.model_dump(mode="json")),
                        self._json(card.model_dump(mode="json")) if card else None,
                        tenant_id,
                        publication.operation_id,
                    ),
                )
                return Publication(publication.operation_id, report, card)
            return self._publication_row({**existing, "operation_id": publication.operation_id})

    async def _claim_operation(
        self, conn, tenant_id: UUID, publication: Publication, report: ValidationReport
    ) -> None:
        # The claim serializes concurrent requests before the complete outcome
        # is stored. A replay reads the winner rather than inserting a second card.
        await conn.execute(
            """INSERT INTO mcp_formulation.publication (
                id, tenant_id, operation_id, input, input_hash, status,
                rule_set_version, implementation_version, report, artifact_card, created_at
            ) VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s, %s, NULL, NULL, NOW())
            ON CONFLICT (tenant_id, operation_id) DO NOTHING""",
            (
                "00000000-0000-7000-8000-000000000000",
                tenant_id,
                publication.operation_id,
                self._json(report.input),
                report.input_hash,
                "pending",
                report.rule_set_version,
                report.implementation_version,
            ),
        )

    async def get_publication(self, tenant_id: UUID, operation_id: str) -> Publication | None:
        async with self._pool.connection() as conn:
            return await self._publication(conn, tenant_id, operation_id)

    async def get_validation(self, tenant_id: UUID, validation_id: UUID) -> Publication | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT operation_id, report, artifact_card "
                "FROM mcp_formulation.publication WHERE tenant_id = %s AND id = %s",
                (tenant_id, validation_id),
            )
            row = await cursor.fetchone()
        return self._publication_row(row) if row else None

    @staticmethod
    async def _publication(conn, tenant_id: UUID, operation_id: str) -> Publication:
        cursor = await conn.execute(
            "SELECT operation_id, report, artifact_card "
            "FROM mcp_formulation.publication WHERE tenant_id = %s AND operation_id = %s",
            (tenant_id, operation_id),
        )
        row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("publication disappeared in its local transaction")
        return PostgresFormulationRepository._publication_row(row)

    @staticmethod
    def _publication_row(row) -> Publication:
        return Publication(
            operation_id=row["operation_id"],
            report=ValidationReport.model_validate(row["report"]),
            card=(
                ArtifactCard.model_validate(row["artifact_card"]) if row["artifact_card"] else None
            ),
        )

    async def count_publications(self, tenant_id: UUID) -> int:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT COUNT(*) AS count FROM mcp_formulation.publication "
                "WHERE tenant_id = %s AND status IN ('passed', 'passed_with_warnings')",
                (tenant_id,),
            )
            row = await cursor.fetchone()
        return int(row["count"])

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)
