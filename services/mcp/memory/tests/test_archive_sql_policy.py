from __future__ import annotations

from uuid import uuid4

import pytest
from memory.adapter.sql.postgres_policy import (
    PostgresArchiveSelectPolicy,
    PostgresSelectPolicy,
    SqlRejected,
)
from memory.application.hotnote.model import ActorIdentity

RECORD_ID = "00000000-0000-0000-0000-0000000000a1"
OTHER_RECORD_ID = "00000000-0000-0000-0000-0000000000b2"


class TestArchiveSqlPolicy:
    @pytest.fixture
    def policy(self) -> PostgresArchiveSelectPolicy:
        return PostgresArchiveSelectPolicy(
            ActorIdentity(uuid4(), uuid4(), uuid4(), "member"), uuid4(), row_limit=100
        )

    @pytest.mark.parametrize(
        "sql",
        [
            # Writes and DDL
            "DELETE FROM canonical_archive",
            "UPDATE canonical_archive SET kind = 'forged'",
            "INSERT INTO canonical_archive (kind) VALUES ('x')",
            "DROP VIEW canonical_archive",
            "ALTER VIEW canonical_archive RENAME TO leaked",
            "TRUNCATE canonical_archive",
            "CREATE TABLE stolen (id uuid)",
            "GRANT SELECT ON canonical_archive TO public",
            # Multiple statements / comments
            "SELECT record_id FROM canonical_archive; SELECT kind FROM canonical_archive",
            "SELECT record_id FROM canonical_archive; -- trailing\n",
            "SELECT record_id FROM canonical_archive -- comment\n",
            "SELECT record_id FROM canonical_archive /* hidden */",
            # Cross-schema, base tables, other views, aliases and qualified names
            "SELECT record_id FROM session.raw_archive_record",
            "SELECT id FROM session.raw_archive_record",
            "SELECT record_id FROM session.raw_archive_search_entry",
            "SELECT record_id FROM mcp_memory.raw_archive_canonical_scoped",
            "SELECT record_id FROM mcp_memory.memory_index",
            "SELECT index_id FROM memory_index",
            "SELECT index_id FROM memory_index_scoped",
            "SELECT pg_catalog.version()",
            "SELECT record_id FROM canonical_archive, session.raw_archive_record",
            "SELECT a.record_id FROM canonical_archive AS a",
            "SELECT canonical_archive.record_id FROM canonical_archive",
            "SELECT record_id FROM public.canonical_archive",
            # Projection escapes and system functions
            "SELECT * FROM canonical_archive",
            "SELECT pg_read_file('/etc/passwd') FROM canonical_archive",
            "SELECT pg_sleep(20) FROM canonical_archive",
            "SELECT current_database() FROM canonical_archive",
            "SELECT current_user FROM canonical_archive",
            "SELECT version() FROM canonical_archive",
            "SELECT now() FROM canonical_archive",
            "SELECT random() FROM canonical_archive",
            "SELECT lo_import('/etc/passwd') FROM canonical_archive",
            "SELECT DISTINCT kind FROM canonical_archive",
            # Unauthorized scope probing and tenant columns
            "SELECT tenant_id FROM canonical_archive",
            "SELECT session_id FROM canonical_archive",
            "SELECT user_id FROM canonical_archive",
            "SELECT record_id FROM canonical_archive "
            "WHERE tenant_id = '00000000-0000-0000-0000-000000000001'",
            "SELECT record_id FROM canonical_archive "
            "WHERE session_id = current_setting('sextans.session_id')",
            # Joins, subqueries, unions, window functions, CTE
            "SELECT record_id FROM canonical_archive UNION SELECT index_id FROM memory_index",
            "SELECT record_id FROM canonical_archive UNION ALL "
            "SELECT record_id FROM canonical_archive",
            "SELECT record_id FROM canonical_archive JOIN canonical_archive AS other ON true",
            "SELECT record_id FROM (SELECT record_id FROM canonical_archive) AS nested",
            "SELECT record_id FROM canonical_archive "
            "WHERE record_id IN (SELECT record_id FROM canonical_archive)",
            "SELECT record_id FROM canonical_archive "
            "WHERE sequence IN (SELECT sequence FROM canonical_archive)",
            "SELECT record_id FROM canonical_archive "
            "WHERE EXISTS (SELECT 1 FROM canonical_archive)",
            "SELECT row_number() OVER (ORDER BY sequence) FROM canonical_archive",
            "WITH x AS (SELECT record_id FROM canonical_archive) SELECT record_id FROM x",
            "WITH x AS (DELETE FROM canonical_archive RETURNING record_id) SELECT record_id FROM x",
            # Locking, INTO, COPY, LIMIT/OFFSET
            "SELECT record_id FROM canonical_archive FOR UPDATE",
            "SELECT record_id INTO stolen FROM canonical_archive",
            "COPY (SELECT record_id FROM canonical_archive) TO STDOUT",
            "SELECT record_id FROM canonical_archive LIMIT ALL",
            "SELECT record_id FROM canonical_archive OFFSET 5 LIMIT 5",
            "SELECT record_id FROM canonical_archive LIMIT 0",
            "SELECT record_id FROM canonical_archive LIMIT '10'",
            "SELECT record_id FROM canonical_archive LIMIT (SELECT 5)",
            # Predicate type and escape violations
            "SELECT record_id FROM canonical_archive WHERE sequence = 'ten'",
            "SELECT record_id FROM canonical_archive WHERE record_id = 'not-a-uuid'",
            "SELECT record_id FROM canonical_archive WHERE content_text = 123",
            "SELECT record_id FROM canonical_archive WHERE kind ILIKE 42",
            "SELECT record_id FROM canonical_archive WHERE kind ILIKE '%x%' ESCAPE '!'",
            "SELECT record_id FROM canonical_archive WHERE created_at >= now()",
            "SELECT record_id FROM canonical_archive WHERE content_text = current_user",
            "SELECT record_id FROM canonical_archive WHERE CAST(content_text AS text) LIKE '%x%'",
            "SELECT record_id FROM canonical_archive WHERE content_text = 'x'::varchar",
            "SELECT record_id FROM canonical_archive WHERE TRUE",
            "SELECT record_id FROM canonical_archive WHERE 1 = 1",
            "SELECT record_id FROM canonical_archive WHERE sequence @> '[1]'",
            "SELECT record_id FROM canonical_archive WHERE kind ? 'x'",
            "SELECT record_id FROM canonical_archive ORDER BY random()",
            "SELECT record_id FROM canonical_archive ORDER BY tenant_id",
            "SELECT record_id FROM canonical_archive "
            "ORDER BY sequence, kind, role, actor_id, run_id",
            "SELECT record_id FROM canonical_archive; DROP TABLE session.raw_archive_record",
            "SELECT record_id FROM canonical_archive\x00",
        ],
    )
    def test_policy_rejects_writes_system_functions_cross_schema_and_escapes(
        self, policy: PostgresArchiveSelectPolicy, sql: str
    ) -> None:
        with pytest.raises(SqlRejected):
            policy.compile(sql)

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT record_id, sequence, kind FROM canonical_archive",
            f"SELECT record_id, kind, content_text FROM canonical_archive "
            f"WHERE record_id = '{RECORD_ID}'",
            "SELECT sequence, kind FROM canonical_archive WHERE kind = 'tool.result' "
            "AND sequence BETWEEN 10 AND 50 AND actor_kind <> 'user' "
            "ORDER BY sequence ASC LIMIT 25",
            "SELECT record_id, byte_length FROM canonical_archive "
            "WHERE byte_length >= 1024 AND content_text ILIKE '%电导率%' "
            "ORDER BY byte_length DESC, sequence ASC",
            "SELECT record_id FROM canonical_archive "
            "WHERE created_at >= '2026-01-01T00:00:00Z'::timestamptz AND kind IS NOT NULL "
            "ORDER BY created_at DESC LIMIT 5",
            f"SELECT sequence, kind FROM canonical_archive "
            f"WHERE record_id IN ('{RECORD_ID}', '{OTHER_RECORD_ID}') ORDER BY sequence DESC",
            "SELECT sha256, provenance FROM canonical_archive WHERE provenance = 'raw_fact'",
        ],
    )
    def test_policy_rewrites_valid_selects_to_canonical_scoped_view(
        self, policy: PostgresArchiveSelectPolicy, sql: str
    ) -> None:
        compiled = policy.compile(sql)
        assert "mcp_memory.raw_archive_canonical_scoped" in compiled.sql
        assert "canonical_archive" not in compiled.sql
        assert compiled.parameters == ()
        limit_part = compiled.sql.upper().split("LIMIT")[-1].strip()
        assert int(limit_part.split()[0]) <= 100

    def test_policy_caps_limit_at_configured_row_limit(
        self, policy: PostgresArchiveSelectPolicy
    ) -> None:
        capped = policy.compile("SELECT record_id FROM canonical_archive LIMIT 5000")
        assert capped.sql.rstrip().endswith("LIMIT 100")
        unbounded = policy.compile("SELECT record_id FROM canonical_archive")
        assert unbounded.sql.rstrip().endswith("LIMIT 100")
        exact = policy.compile("SELECT record_id FROM canonical_archive LIMIT 7")
        assert exact.sql.rstrip().endswith("LIMIT 7")


    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT count(*) FROM canonical_archive",
            "SELECT count(sequence) FROM canonical_archive",
            "SELECT kind, COUNT(*) AS cnt FROM canonical_archive GROUP BY kind ORDER BY cnt DESC",
            "SELECT kind, count(sequence) AS n FROM canonical_archive WHERE sequence >= 1 "
            "GROUP BY kind ORDER BY kind ASC LIMIT 10",
            "SELECT kind, COUNT(*) FROM canonical_archive GROUP BY kind",
        ],
    )
    def test_safe_count_and_group_by_are_compiled_to_scoped_view(self, policy, sql: str) -> None:
        compiled = policy.compile(sql)
        assert "mcp_memory" in compiled.sql and "raw_archive_canonical_scoped" in compiled.sql
        assert "canonical_archive" not in compiled.sql.replace("raw_archive_canonical_scoped", "")
        assert compiled.parameters == ()

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT COUNT(DISTINCT kind) FROM canonical_archive",
            "SELECT COUNT(1) FROM canonical_archive",
            "SELECT SUM(byte_length) FROM canonical_archive",
            "SELECT AVG(byte_length) FROM canonical_archive",
            "SELECT MIN(sequence) FROM canonical_archive",
            "SELECT MAX(sequence) FROM canonical_archive",
            "SELECT kind, COUNT(*) FROM canonical_archive GROUP BY kind HAVING COUNT(*) > 1",
            "SELECT kind, COUNT(*) FROM canonical_archive GROUP BY ROLLUP(kind)",
            "SELECT kind, COUNT(*) FROM canonical_archive GROUP BY CUBE(kind)",
            "SELECT kind, COUNT(*) FROM canonical_archive GROUP BY content_text",
            "SELECT kind, COUNT(*) FROM canonical_archive GROUP BY tenant_id",
            "SELECT kind, COUNT(*) FROM canonical_archive",
            "SELECT kind, COUNT(*) AS kind FROM canonical_archive GROUP BY kind",
            "SELECT COUNT(*) OVER (ORDER BY sequence) FROM canonical_archive",
            "SELECT COUNT(*) FILTER (WHERE kind = 'tool.result') FROM canonical_archive",
            "SELECT kind, COUNT(*) AS cnt FROM canonical_archive GROUP BY kind ORDER BY random()",
            "SELECT kind, COUNT(*) AS cnt FROM canonical_archive "
            "GROUP BY kind ORDER BY content_text",
            "SELECT COUNT(tenant_id) FROM canonical_archive",
            "SELECT COUNT(session_id) FROM canonical_archive",
            "SELECT COUNT(user_id) FROM canonical_archive",
            "SELECT COUNT(*) FROM canonical_archive "
            "WHERE sequence = (SELECT MAX(sequence) FROM canonical_archive)",
            "SELECT kind, COUNT(*) FROM canonical_archive GROUP BY kind LIMIT 0",
        ],
    )
    def test_unsafe_aggregates_are_rejected(self, policy, sql: str) -> None:
        with pytest.raises(SqlRejected):
            policy.compile(sql)

    def test_safe_aggregate_limit_is_bounded_to_row_limit(self, policy) -> None:
        bounded = policy.compile(
            "SELECT kind, COUNT(*) FROM canonical_archive GROUP BY kind LIMIT 5000"
        )
        assert bounded.sql.rstrip().endswith("LIMIT 100")

    def test_memory_index_policy_rejection_surface_is_unchanged(self) -> None:
        index_policy = PostgresSelectPolicy(
            ActorIdentity(uuid4(), uuid4(), uuid4(), "member"), uuid4(), row_limit=100
        )
        for sql in (
            "SELECT record_id, kind FROM canonical_archive",
            "SELECT sequence, content_text FROM canonical_archive",
            "SELECT record_id FROM canonical_archive LIMIT 5000",
            "SELECT content_text FROM memory_index",
            "SELECT byte_length FROM memory_index",
            "SELECT record_id FROM session.raw_archive_record",
            "SELECT COUNT(*) FROM memory_index",
            "SELECT COUNT(index_id) FROM memory_index",
            "SELECT reason, COUNT(*) FROM memory_index GROUP BY reason",
        ):
            with pytest.raises(SqlRejected):
                index_policy.compile(sql)
