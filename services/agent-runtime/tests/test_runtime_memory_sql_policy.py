from __future__ import annotations

from uuid import UUID

import pytest
from runtime.app.memory.errors import MemorySqlRejected
from runtime.app.memory.records import ActorRecordFilter
from runtime.app.memory.sql_policy import (
    MEMORY_SQL_VIEWS,
    MemorySqlCompiler,
    MemorySqlScope,
)

TENANT_ID = UUID("11111111-1111-1111-1111-111111111111")
SESSION_ID = UUID("22222222-2222-2222-2222-222222222222")
OWNER_ID = UUID("33333333-3333-3333-3333-333333333333")
RECORD_ID = "00000000-0000-0000-0000-0000000000a1"
OTHER_RECORD_ID = "00000000-0000-0000-0000-0000000000b2"


class CompilerFactory:
    def main(self, row_limit: int = 100) -> MemorySqlCompiler:
        return MemorySqlCompiler(
            MEMORY_SQL_VIEWS,
            MemorySqlScope(
                tenant_id=TENANT_ID,
                session_id=SESSION_ID,
                owner_id=OWNER_ID,
                record_filter=ActorRecordFilter(
                    runtime_actors_only=True, actor_kind=None, actor_id=None
                ),
                card_filter=None,
            ),
            limit_cap=row_limit,
        )

    TEAMMATE_ACTOR_ID = "teammate:44444444-4444-4444-4444-444444444444"

    def teammate(self, row_limit: int = 100) -> MemorySqlCompiler:
        actor = CompilerFactory.TEAMMATE_ACTOR_ID
        return MemorySqlCompiler(
            MEMORY_SQL_VIEWS,
            MemorySqlScope(
                tenant_id=TENANT_ID,
                session_id=SESSION_ID,
                owner_id=OWNER_ID,
                record_filter=ActorRecordFilter(
                    runtime_actors_only=False, actor_kind="teammate", actor_id=actor
                ),
                card_filter=ActorRecordFilter(
                    runtime_actors_only=False, actor_kind="teammate", actor_id=actor
                ),
            ),
            limit_cap=row_limit,
        )


COMPILERS = CompilerFactory()


class TestMemorySqlRejections:
    @pytest.mark.parametrize(
        "sql",
        [
            "DELETE FROM canonical_archive",
            "UPDATE memory_card SET value = 'forged'",
            "INSERT INTO memory_card (key) VALUES ('x')",
            "DROP VIEW canonical_archive",
            "ALTER VIEW memory_card RENAME TO leaked",
            "TRUNCATE memory_card",
            "CREATE TABLE stolen (id uuid)",
            "GRANT SELECT ON memory_card TO public",
            "SELECT record_id FROM canonical_archive; SELECT kind FROM canonical_archive",
            "SELECT record_id FROM canonical_archive; -- trailing\n",
            "SELECT record_id FROM canonical_archive -- comment\n",
            "SELECT record_id FROM canonical_archive /* hidden */",
            "SELECT record_id FROM session.raw_archive_record",
            "SELECT card_id FROM runtime_memory.memory_card",
            "SELECT record_id FROM session.raw_archive_search_entry",
            "SELECT record_id FROM canonical_archive, session.raw_archive_record",
            "SELECT a.record_id FROM canonical_archive AS a",
            "SELECT canonical_archive.record_id FROM canonical_archive",
            "SELECT record_id FROM public.canonical_archive",
            "SELECT * FROM canonical_archive",
            "SELECT * FROM memory_card",
            "SELECT pg_read_file('/etc/passwd') FROM canonical_archive",
            "SELECT pg_sleep(20) FROM canonical_archive",
            "SELECT current_database() FROM canonical_archive",
            "SELECT current_user FROM canonical_archive",
            "SELECT version() FROM canonical_archive",
            "SELECT now() FROM canonical_archive",
            "SELECT random() FROM canonical_archive",
            "SELECT DISTINCT kind FROM canonical_archive",
            "SELECT tenant_id FROM canonical_archive",
            "SELECT session_id FROM canonical_archive",
            "SELECT user_id FROM canonical_archive",
            "SELECT tenant_id FROM memory_card",
            "SELECT session_id FROM memory_card",
            "SELECT record_id FROM canonical_archive UNION SELECT record_id FROM canonical_archive",
            "SELECT record_id FROM canonical_archive "
            "JOIN canonical_archive AS other ON true",
            "SELECT record_id FROM (SELECT record_id FROM canonical_archive) AS nested",
            "SELECT record_id FROM canonical_archive "
            "WHERE record_id IN (SELECT record_id FROM canonical_archive)",
            "SELECT record_id FROM canonical_archive "
            "WHERE EXISTS (SELECT 1 FROM canonical_archive)",
            "SELECT row_number() OVER (ORDER BY sequence) FROM canonical_archive",
            "WITH x AS (SELECT record_id FROM canonical_archive) SELECT record_id FROM x",
            "SELECT record_id FROM canonical_archive FOR UPDATE",
            "SELECT record_id INTO stolen FROM canonical_archive",
            "COPY (SELECT record_id FROM canonical_archive) TO STDOUT",
            "SELECT record_id FROM canonical_archive LIMIT ALL",
            "SELECT record_id FROM canonical_archive OFFSET 5 LIMIT 5",
            "SELECT record_id FROM canonical_archive LIMIT 0",
            "SELECT record_id FROM canonical_archive LIMIT '10'",
            "SELECT record_id FROM canonical_archive LIMIT (SELECT 5)",
            "SELECT record_id FROM canonical_archive WHERE sequence = 'ten'",
            "SELECT record_id FROM canonical_archive WHERE record_id = 'not-a-uuid'",
            "SELECT record_id FROM canonical_archive WHERE content_text = 123",
            "SELECT record_id FROM canonical_archive WHERE kind ILIKE 42",
            "SELECT record_id FROM canonical_archive WHERE kind ILIKE '%x%' ESCAPE '!'",
            "SELECT record_id FROM canonical_archive WHERE created_at >= now()",
            "SELECT record_id FROM canonical_archive WHERE TRUE",
            "SELECT record_id FROM canonical_archive WHERE 1 = 1",
            "SELECT record_id FROM canonical_archive WHERE sequence @> '[1]'",
            "SELECT record_id FROM canonical_archive WHERE kind ? 'x'",
            "SELECT record_id FROM canonical_archive ORDER BY random()",
            "SELECT record_id FROM canonical_archive ORDER BY tenant_id",
            "SELECT record_id FROM canonical_archive "
            "ORDER BY sequence, kind, role, actor_id, run_id",
            "SELECT record_id FROM canonical_archive\x00",
            "SELECT card_id FROM memory_card WHERE pinned = 'yes'",
            "SELECT card_id FROM memory_card WHERE pinned > true",
            "SELECT value FROM memory_card WHERE value = current_user",
            "SELECT new_column FROM memory_card",
            "SELECT card_id FROM memory_card_history WHERE state = 1",
        ],
    )
    def test_rejects_unsafe_sql(self, sql: str) -> None:
        with pytest.raises(MemorySqlRejected):
            COMPILERS.main().compile(sql)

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
            "SELECT kind, COUNT(*) FROM canonical_archive GROUP BY content_text",
            "SELECT kind, COUNT(*) FROM canonical_archive GROUP BY tenant_id",
            "SELECT kind, COUNT(*) FROM canonical_archive",
            "SELECT kind, COUNT(*) AS kind FROM canonical_archive GROUP BY kind",
            "SELECT COUNT(*) OVER (ORDER BY sequence) FROM canonical_archive",
            "SELECT COUNT(*) FILTER (WHERE kind = 'tool.result') FROM canonical_archive",
            "SELECT key, COUNT(*) FROM memory_card GROUP BY actor_id",
            "SELECT kind, COUNT(*) AS cnt FROM memory_card GROUP BY kind ORDER BY value",
        ],
    )
    def test_rejects_unsafe_aggregates(self, sql: str) -> None:
        with pytest.raises(MemorySqlRejected):
            COMPILERS.main().compile(sql)


class TestMemorySqlScopeInjection:
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT record_id, sequence, kind FROM canonical_archive",
            "SELECT record_id, kind, content_text FROM canonical_archive "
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
            "SELECT card_id, key, kind, pinned FROM memory_card WHERE pinned = true "
            "ORDER BY key DESC LIMIT 10",
            "SELECT card_id, key FROM memory_card WHERE kind = 'note' AND tags @> '[\"x\"]'::jsonb",
            "SELECT card_id, state FROM memory_card_history WHERE state = 'superseded' "
            "AND value IS NULL ORDER BY version DESC",
            "SELECT card_id FROM memory_card WHERE key LIKE 'goal/%' AND version BETWEEN 1 AND 3",
            "SELECT card_id FROM memory_card WHERE card_id IN "
            f"('{RECORD_ID}', '{OTHER_RECORD_ID}')",
        ],
    )
    def test_injects_runtime_scope_and_keeps_view_allowlist(self, sql: str) -> None:
        compiled = COMPILERS.main().compile(sql)
        assert "runtime_memory." in compiled.sql
        assert str(TENANT_ID) in compiled.sql
        assert str(SESSION_ID) in compiled.sql
        assert str(OWNER_ID) in compiled.sql or "memory_card" in sql
        if "memory_card_history" in sql:
            assert "runtime_memory.memory_card_history" in compiled.sql
        elif "memory_card" in sql:
            assert "runtime_memory.memory_card_active" in compiled.sql
        else:
            assert "runtime_memory.canonical_archive" in compiled.sql
            assert "actor_kind IN ('main_assistant', 'teammate')" in compiled.sql
            assert "actor_id <> ''" in compiled.sql
            assert "user_id = '" + str(OWNER_ID) + "'" in compiled.sql
        limit_part = compiled.sql.upper().split("LIMIT")[-1].strip()
        assert int(limit_part.split()[0]) <= 100
        # Scope columns never appear in the outer projection selected by the agent.
        assert "SELECT tenant_id" not in compiled.sql

    def test_teammate_scope_filters_actor_on_records_and_cards(self) -> None:
        compiler = COMPILERS.teammate()
        actor_id = CompilerFactory.TEAMMATE_ACTOR_ID
        compiled = compiler.compile("SELECT record_id FROM canonical_archive")
        assert "actor_kind = 'teammate'" in compiled.sql
        assert f"actor_id = '{actor_id}'" in compiled.sql
        cards = compiler.compile("SELECT card_id FROM memory_card").sql
        assert "actor_kind = 'teammate'" in cards
        assert f"actor_id = '{actor_id}'" in cards

    def test_main_card_scope_has_no_actor_filter(self) -> None:
        compiled = COMPILERS.main().compile("SELECT card_id FROM memory_card").sql
        assert "actor_kind = " not in compiled
        assert "runtime_memory.memory_card_active" in compiled

    def test_caps_and_defaults_limit(self) -> None:
        capped = COMPILERS.main().compile(
            "SELECT record_id FROM canonical_archive LIMIT 5000"
        )
        assert capped.sql.rstrip().endswith("LIMIT 100")
        unbounded = COMPILERS.main().compile("SELECT record_id FROM canonical_archive")
        assert unbounded.sql.rstrip().endswith("LIMIT 100")
        exact = COMPILERS.main().compile(
            "SELECT record_id FROM canonical_archive LIMIT 7"
        )
        assert exact.sql.rstrip().endswith("LIMIT 7")

    def test_allows_count_and_group_by(self) -> None:
        for sql in [
            "SELECT count(*) FROM canonical_archive",
            "SELECT count(sequence) FROM canonical_archive",
            "SELECT kind, COUNT(*) AS cnt FROM canonical_archive GROUP BY kind ORDER BY cnt DESC",
            "SELECT kind, count(sequence) AS n FROM canonical_archive WHERE sequence >= 1 "
            "GROUP BY kind ORDER BY kind ASC LIMIT 10",
            "SELECT kind, COUNT(*) FROM canonical_archive GROUP BY kind",
            "SELECT kind, COUNT(*) FROM memory_card GROUP BY kind",
            "SELECT state, COUNT(*) FROM memory_card_history GROUP BY state",
        ]:
            compiled = COMPILERS.main().compile(sql)
            assert "LIMIT" in compiled.sql
