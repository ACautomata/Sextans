from __future__ import annotations

from uuid import uuid4

import pytest
from memory.adapter.sql.postgres_policy import PostgresSelectPolicy, SqlRejected
from memory.application.hot_note.model import ActorIdentity


@pytest.fixture
def policy() -> PostgresSelectPolicy:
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
    ],
)
def test_structured_policy_rejects_non_select_and_escape_paths(policy, sql) -> None:
    with pytest.raises(SqlRejected):
        policy.compile(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT index_id FROM memory_index WHERE index_id = '00000000-0000-0000-0000-000000000001'",
        "SELECT summary FROM memory_index "
        "WHERE index_id = '00000000-0000-0000-0000-000000000001' LIMIT 1000",
        "SELECT index_id, summary FROM memory_index "
        "WHERE record_id = '00000000-0000-0000-0000-000000000001'",
    ],
)
def test_policy_always_adds_task_scope_and_bounded_limit(policy, sql) -> None:
    compiled = policy.compile(sql)
    assert "memory_index_scoped" in compiled.sql
    assert compiled.sql.rstrip().endswith("LIMIT 100")
    assert compiled.parameters == ()


def test_policy_allows_explicit_fields_task_lookup_and_limit(policy) -> None:
    compiled = policy.compile(
        "SELECT index_id, reason FROM memory_index "
        "WHERE index_id = '00000000-0000-0000-0000-000000000001' LIMIT 5"
    )
    assert compiled.sql.rstrip().endswith("LIMIT 5")
    assert "memory_index_scoped" in compiled.sql


def test_policy_rejects_implicit_unbounded_distinct_and_set_operations(policy) -> None:
    for sql in (
        "SELECT DISTINCT index_id FROM memory_index",
        "SELECT index_id FROM memory_index UNION ALL SELECT index_id FROM memory_index",
        "SELECT index_id FROM (SELECT index_id FROM memory_index) AS nested",
        "SELECT index_id FROM memory_index JOIN memory_index AS other ON true",
        "SELECT current_database()",
        "SELECT index_id FROM memory_index; -- trailing\n",
        "SELECT count(*) FROM memory_index WHERE index_id = '00000000-0000-0000-0000-000000000001'",
        "SELECT index_id FROM memory_index "
        "WHERE index_id = '00000000-0000-0000-0000-000000000001' "
        "OR index_id = '00000000-0000-0000-0000-000000000002'",
        "SELECT index_id FROM memory_index "
        "WHERE index_id = '00000000-0000-0000-0000-000000000001' "
        "ORDER BY created_at",
        "SELECT record_id FROM memory_index "
        "WHERE record_id = '00000000-0000-0000-0000-000000000001'",
    ):
        with pytest.raises(SqlRejected):
            policy.compile(sql)
