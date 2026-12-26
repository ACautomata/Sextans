from __future__ import annotations

from uuid import uuid4

import pytest
from memory.adapter.sql.postgres_policy import PostgresSelectPolicy, SqlRejected
from memory.application.hotnote.model import ActorIdentity

INDEX_ID = "00000000-0000-0000-0000-000000000001"
OTHER_ID = "00000000-0000-0000-0000-000000000002"


class TestMemorySql:
    @pytest.fixture
    def policy(self) -> PostgresSelectPolicy:
        return PostgresSelectPolicy(
            ActorIdentity(uuid4(), uuid4(), uuid4(), "member"), uuid4(), row_limit=100
        )

    @pytest.mark.parametrize(
        "sql",
        [
            "DELETE FROM memory_index",
            "DROP TABLE memory_index",
            "SELECT index_id FROM memory_index; SELECT summary FROM memory_index",
            "SELECT index_id FROM session.raw_archive_record",
            "SELECT index_id FROM mcp_memory.memory_index",
            "SELECT index_id FROM memory_index UNION SELECT index_id FROM memory_index",
            "SELECT index_id FROM memory_index -- WHERE tenant_id IS NOT NULL",
            "SELECT index_id FROM memory_index /* hidden UNION */",
            "SELECT pg_read_file('/etc/passwd') FROM memory_index",
            "SELECT index_id FROM memory_index, pg_catalog.pg_authid",
            "SELECT index_id FROM memory_index WHERE tenant_id = current_user",
            "SELECT index_id FROM memory_index WHERE pg_sleep(20) IS NULL",
            "SELECT index_id FROM memory_index WHERE lo_import('/etc/passwd') > 0",
            "SELECT index_id FROM memory_index FOR UPDATE",
            "WITH changed AS (DELETE FROM memory_index RETURNING index_id) SELECT * FROM changed",
            "SELECT index_id INTO other_table FROM memory_index",
            "COPY (SELECT index_id FROM memory_index) TO PROGRAM 'id'",
            "SELECT index_id FROM memory_index LIMIT ALL",
            "SELECT index_id FROM memory_index OFFSET 5 LIMIT 5",
            "SELECT index_id FROM memory_index WHERE summary = (SELECT 'x')",
            "SELECT index_id FROM memory_index WHERE summary ILIKE '%x%' ESCAPE '!'",
            "SELECT index_id FROM memory_index WHERE tags ?| array['a','b']",
            "SELECT index_id FROM memory_index WHERE tags @> '{\"a\": 1}'",
            "SELECT index_id FROM memory_index WHERE tags @> 'not json'",
            "SELECT index_id FROM memory_index WHERE version = '1'",
            "SELECT index_id FROM memory_index WHERE index_id = 'not-a-uuid'",
            "SELECT index_id FROM memory_index WHERE created_at >= now()",
            "SELECT index_id FROM memory_index WHERE summary = 'x'::varchar",
            "SELECT index_id FROM memory_index WHERE summary = 'x'::text::text",
            "SELECT index_id FROM memory_index AS hidden",
            "SELECT index_id FROM memory_index WHERE summary = 'x' OR pg_sleep(20) IS NULL",
            "SELECT index_id FROM memory_index ORDER BY random()",
            "SELECT index_id FROM memory_index WHERE TRUE",
            "SELECT index_id FROM memory_index WHERE 1 = 1",
            "SELECT index_id FROM memory_index WHERE CAST(summary AS text) LIKE '%x%'",
        ],
    )
    def test_structured_policy_rejects_non_select_and_escape_paths(self, policy, sql) -> None:
        with pytest.raises(SqlRejected):
            policy.compile(sql)

    @pytest.mark.parametrize(
        "sql",
        [
            f"SELECT index_id FROM memory_index WHERE index_id = '{INDEX_ID}'",
            f"SELECT summary FROM memory_index WHERE index_id = '{INDEX_ID}' LIMIT 1000",
            f"SELECT index_id, summary FROM memory_index WHERE record_id = '{INDEX_ID}'",
            f"SELECT index_id, summary FROM memory_index WHERE index_id = '{INDEX_ID}' "
            f"OR index_id = '{OTHER_ID}' ORDER BY created_at DESC LIMIT 20",
            "SELECT reason, summary FROM memory_index "
            "WHERE summary ILIKE '%关键%' AND created_at >= '2026-01-01T00:00:00Z' "
            "ORDER BY created_at DESC, index_id ASC LIMIT 25",
            "SELECT index_id, tags FROM memory_index WHERE tags @> '[\"validation\"]'",
            'SELECT index_id FROM memory_index WHERE tags @> \'["validation","safety"]\'::jsonb',
            "SELECT index_id FROM memory_index WHERE tags ? 'validation'",
            "SELECT index_id, record_refs FROM memory_index "
            'WHERE record_refs @> \'[{"record_id": "' + INDEX_ID + "\"}]'",
            "SELECT index_id FROM memory_index WHERE summary IS NOT NULL "
            "AND reason NOT LIKE 'test%' AND created_at BETWEEN '2026-01-01' AND '2026-12-31' "
            "AND version >= 1 ORDER BY created_at DESC",
            f"SELECT reason FROM memory_index WHERE record_id IN ('{INDEX_ID}', '{OTHER_ID}') "
            "LIMIT 5",
            "SELECT index_id FROM memory_index WHERE created_at >= '2026-01-01'::timestamptz",
            "SELECT reason FROM memory_index LIMIT 5",
            "SELECT index_id FROM memory_index WHERE actor_id = 'main-assistant' "
            "ORDER BY created_at DESC",
            f"SELECT summary FROM memory_index WHERE index_id = '{INDEX_ID}'::uuid",
            f"SELECT summary FROM memory_index WHERE index_id <> '{OTHER_ID}' "
            "AND summary NOT ILIKE '%hidden%'",
        ],
    )
    def test_policy_rewrites_valid_metadata_filters_to_scoped_view(self, policy, sql) -> None:
        compiled = policy.compile(sql)
        assert "memory_index_scoped" in compiled.sql
        assert "mcp_memory.memory_index_scoped" in compiled.sql
        assert compiled.parameters == ()
        assert compiled.sql.upper().split("LIMIT")[-1].strip().split()[0].isdigit()
        assert int(compiled.sql.upper().split("LIMIT")[-1].strip().split()[0]) <= 100

    def test_policy_allows_explicit_fields_task_lookup_and_limit(self, policy) -> None:
        compiled = policy.compile(
            f"SELECT index_id, reason FROM memory_index WHERE index_id = '{INDEX_ID}' LIMIT 5"
        )
        assert compiled.sql.rstrip().endswith("LIMIT 5")
        assert "memory_index_scoped" in compiled.sql

    def test_policy_preserves_order_and_caps_oversized_limits(self, policy) -> None:
        compiled = policy.compile(
            "SELECT summary FROM memory_index WHERE summary ILIKE '%x%' "
            "ORDER BY created_at DESC NULLS LAST, index_id ASC LIMIT 1000"
        )
        assert "ORDER BY created_at DESC NULLS LAST, index_id ASC" in compiled.sql
        assert compiled.sql.rstrip().endswith("LIMIT 100")

    def test_policy_rejects_implicit_unbounded_distinct_and_set_operations(self, policy) -> None:
        for sql in (
            "SELECT DISTINCT index_id FROM memory_index",
            "SELECT index_id FROM memory_index UNION ALL SELECT index_id FROM memory_index",
            "SELECT index_id FROM (SELECT index_id FROM memory_index) AS nested",
            "SELECT index_id FROM memory_index JOIN memory_index AS other ON true",
            "SELECT current_database()",
            "SELECT index_id FROM memory_index; -- trailing\n",
            f"SELECT count(*) FROM memory_index WHERE index_id = '{INDEX_ID}'",
            f"SELECT record_id FROM memory_index WHERE record_id = '{INDEX_ID}'",
        ):
            with pytest.raises(SqlRejected):
                policy.compile(sql)
