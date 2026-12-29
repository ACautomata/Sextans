from __future__ import annotations

import dataclasses
import importlib
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
import pytest
from adapter.db.archive.repository import DjangoRawArchiveRepository
from adapter.db.archive.search import DjangoRawArchiveSearchRepository
from adapter.storage.archive import InMemoryRawObjectStore
from application.archive.model import RawArchiveDraft, RawArchiveSearchCandidate
from application.archive.search import RawArchiveSearchIndexPolicy
from application.archive.use_case import BackfillRawArchiveSearch
from django.core.management import call_command
from django.db import IntegrityError, connections, transaction
from test_rbac_api import create_session_row, create_tenant, create_user

_migration_0031 = importlib.import_module(
    "adapter.db.session.migrations.0031_raw_archive_search"
)
_migration_0032 = importlib.import_module(
    "adapter.db.session.migrations.0032_raw_archive_search_trgm"
)


@dataclass(frozen=True)
class LegacyRecordRef:
    record_id: UUID
    key: str


class TestArchiveSearchIndex:
    @pytest.fixture(autouse=True)
    def archive_store(self, settings):
        store = InMemoryRawObjectStore()
        settings.RAW_ARCHIVE_STORE = store
        return store

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_migration_builds_bigram_gin_and_is_repeatable(self) -> None:
        with connections["session"].cursor() as cursor:
            cursor.execute(_migration_0031.FORWARD_SQL)
            cursor.execute(_migration_0031.FORWARD_SQL)
            cursor.execute(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname='session' AND tablename='raw_archive_search_entry'"
            )
            indexes = {row[0]: row[1] for row in cursor.fetchall()}
        assert "raw_archive_search_bigram_gin" in indexes
        assert "USING gin (tsv_bigram)" in indexes["raw_archive_search_bigram_gin"]
        assert "raw_archive_search_session_seq_idx" in indexes

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_trgm_migration_creates_extension_and_gin_index_repeatable(self) -> None:
        assert _migration_0032.Migration.dependencies == [
            ("session_db", "0031_raw_archive_search")
        ]
        with connections["session"].cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM django_migrations "
                "WHERE app='session_db' AND name='0032_raw_archive_search_trgm'"
            )
            assert cursor.fetchone()[0] == 1
            cursor.execute(_migration_0032.FORWARD_SQL)
            cursor.execute(_migration_0032.FORWARD_SQL)
            cursor.execute(
                "SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'"
            )
            assert cursor.fetchone()[0] == 1
            cursor.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname='session' "
                "AND indexname='raw_archive_search_trgm_gin'"
            )
            row = cursor.fetchone()
        assert row is not None
        assert "USING gin (content_text gin_trgm_ops)" in row[0]

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_live_append_indexes_canonical_and_excludes_model_request(self) -> None:
        tenant = create_tenant()
        user = create_user("member", tenant)
        session = create_session_row(user)
        repository = DjangoRawArchiveRepository()

        record = repository.append(
            RawArchiveDraft.create(
                tenant_id=tenant.id,
                user_id=user.id,
                session_id=session.id,
                run_id="run-live-index",
                actor_kind="main_assistant",
                role="member",
                kind="tool.result",
                payload={"result": "低温电解液在负二十度保持高离子电导率"},
                now=datetime.now(UTC),
            )
        )
        snapshot = repository.append(
            RawArchiveDraft.create(
                tenant_id=tenant.id,
                user_id=user.id,
                session_id=session.id,
                run_id="run-live-index",
                actor_kind="main_assistant",
                role="member",
                kind="model.request",
                payload={"messages": [{"content": "低温电解液 快照污染词"}]},
                now=datetime.now(UTC),
            )
        )
        with connections["session"].cursor() as cursor:
            cursor.execute(
                "SELECT record_id, sequence, kind FROM session.raw_archive_search_entry "
                "WHERE session_id=%s ORDER BY sequence",
                [str(session.id)],
            )
            entries = cursor.fetchall()
            cursor.execute(
                "SELECT count(*) FROM session.raw_archive_search_entry e "
                "WHERE e.tsv_bigram @@ to_tsquery('simple', %s) AND e.session_id=%s",
                ["'低温' | '温电' | '电解'", str(session.id)],
            )
            hit_count = cursor.fetchone()[0]
        assert entries == [(record.id, record.sequence, "tool.result")]
        assert snapshot.kind == "model.request" and hit_count == 1
        with connections["session"].cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM mcp_memory.memory_index_revision WHERE session_id=%s",
                [str(session.id)],
            )
            assert cursor.fetchone()[0] == 0

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_backfill_is_idempotent_and_skips_snapshot_and_pending(
        self, archive_store
    ) -> None:
        tenant = create_tenant()
        user = create_user("member", tenant)
        session = create_session_row(user)
        canonical_a = self._legacy_record(
            archive_store, tenant.id, user.id, session.id, 1, "tool.result",
            {"result": "正极材料克容量达到一百八十毫安时每克"},
        )
        canonical_b = self._legacy_record(
            archive_store, tenant.id, user.id, session.id, 2, "message.completed",
            {"text": "粘结剂用量最终确定为百分之一点五"},
        )
        self._legacy_record(
            archive_store, tenant.id, user.id, session.id, 3, "model.request",
            {"messages": [{"content": "正极材料 克容量 快照"}]},
        )
        pending_key = f"raw/{tenant.id}/{session.id}/{uuid4()}/pending.json"
        with connections["session"].cursor() as cursor:
            cursor.execute(
                "INSERT INTO session.raw_archive_record ("
                "id,tenant_id,user_id,session_id,run_id,sequence,actor_kind,actor_id,role,kind,"
                "object_key,sha256,byte_length,source,complete,integrity,staged_at,created_at,"
                "record_refs) VALUES (%s,%s,%s,%s,'run-backfill',4,'main_assistant','main',"
                "'member','tool.result',%s,%s,10,'raw_runtime',FALSE,'pending',%s,%s,'{}'::uuid[])",
                [uuid4(), str(tenant.id), str(user.id), str(session.id), pending_key,
                 "0" * 64, datetime.now(UTC), datetime.now(UTC)],
            )
        live = DjangoRawArchiveRepository().append(
            RawArchiveDraft.create(
                tenant_id=tenant.id,
                user_id=user.id,
                session_id=session.id,
                run_id="run-live",
                actor_kind="main_assistant",
                role="member",
                kind="tool.result",
                payload={"live": "已经实时索引的记录"},
                now=datetime.now(UTC),
            )
        )

        backfill = BackfillRawArchiveSearch(
            repository=DjangoRawArchiveSearchRepository(),
            objects=archive_store,
            policy=RawArchiveSearchIndexPolicy(),
        )
        with patch.object(archive_store, "get", wraps=archive_store.get) as get_spy:
            first = backfill.execute()
            first_keys = {call.args[0] for call in get_spy.call_args_list}
        live_key = f"raw/{tenant.id}/{session.id}/{live.id}/{live.sha256}.json"
        assert first == 2
        assert canonical_a.key in first_keys and canonical_b.key in first_keys
        assert live_key not in first_keys

        with patch.object(archive_store, "get", wraps=archive_store.get) as second_spy:
            second = backfill.execute()
            assert second == 0
            assert second_spy.call_count == 0

        with connections["session"].cursor() as cursor:
            cursor.execute(
                "SELECT record_id, kind FROM session.raw_archive_search_entry "
                "WHERE session_id=%s ORDER BY sequence",
                [str(session.id)],
            )
            rows = cursor.fetchall()
        assert [row[0] for row in rows] == [
            canonical_a.record_id, canonical_b.record_id, live.id
        ]

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_storage_layer_rejects_model_request_and_management_command_runs(
        self, archive_store
    ) -> None:
        tenant = create_tenant()
        user = create_user("member", tenant)
        session = create_session_row(user)
        legacy = self._legacy_record(
            archive_store, tenant.id, user.id, session.id, 1, "tool.result",
            {"text": "迁移前已存在的电解液配方证据"},
        )
        call_command("backfill_raw_archive_search")
        with connections["session"].cursor() as cursor:
            cursor.execute(
                "SELECT record_id FROM session.raw_archive_search_entry WHERE session_id=%s",
                [str(session.id)],
            )
            assert cursor.fetchall() == [(legacy.record_id,)]

        with (
            pytest.raises(IntegrityError),
            transaction.atomic(using="session"),
            connections["session"].cursor() as cursor,
        ):
            cursor.execute(
                "INSERT INTO session.raw_archive_search_entry ("
                "record_id,tenant_id,user_id,session_id,actor_kind,actor_id,role,kind,"
                "sequence,content_text,tsv_bigram,sha256,byte_length,created_at) "
                "VALUES (%s,%s,%s,%s,'main_assistant','main','member','model.request',"
                "99,'forged',to_tsvector('simple','forged'),%s,6,now())",
                [uuid4(), str(tenant.id), str(user.id), str(session.id), "a" * 64],
            )

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_runtime_and_memory_role_grants_on_search_table(self) -> None:
        tenant = create_tenant()
        user = create_user("member", tenant)
        session = create_session_row(user)
        record = DjangoRawArchiveRepository().append(
            RawArchiveDraft.create(
                tenant_id=tenant.id,
                user_id=user.id,
                session_id=session.id,
                run_id="run-role-grants",
                actor_kind="main_assistant",
                role="member",
                kind="tool.result",
                payload={"text": "角色授权下的电解液数据"},
                now=datetime.now(UTC),
            )
        )
        db_settings = connections["session"].settings_dict
        dsn = (
            f"host={db_settings['HOST']} port={db_settings['PORT']} "
            f"dbname={db_settings['NAME']} user={db_settings['USER']} "
            f"password={db_settings['PASSWORD']}"
        )
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("BEGIN")
            conn.execute("SET LOCAL ROLE agent_runtime")
            cursor = conn.execute(
                "INSERT INTO session.raw_archive_search_entry ("
                "record_id,tenant_id,user_id,session_id,actor_kind,actor_id,role,kind,"
                "sequence,content_text,tsv_bigram,sha256,byte_length,created_at) "
                "VALUES (%s,%s,%s,%s,'main_assistant','main','member','tool.result',"
                "999,'extra',to_tsvector('simple','extra'),%s,5,now()) "
                "ON CONFLICT (record_id) DO NOTHING",
                (str(uuid4()), str(tenant.id), str(user.id), str(session.id), "b" * 64),
            )
            assert cursor.rowcount == 1
            conn.execute("ROLLBACK")

            conn.execute("BEGIN")
            conn.execute("SET LOCAL ROLE mcp_memory")
            count = conn.execute(
                "SELECT count(*) FROM session.raw_archive_search_entry WHERE record_id=%s",
                (str(record.id),),
            ).fetchone()[0]
            assert count == 1
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(
                    "INSERT INTO session.raw_archive_search_entry ("
                    "record_id,tenant_id,user_id,session_id,actor_kind,actor_id,role,kind,"
                    "sequence,content_text,tsv_bigram,sha256,byte_length,created_at) "
                    "VALUES (gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),"
                    "gen_random_uuid(),'main_assistant','main','member','tool.result',"
                    "998,'x',to_tsvector('simple','x'),'c',1,now())"
                )
            conn.execute("ROLLBACK")

            conn.execute("BEGIN")
            conn.execute("SET LOCAL ROLE mcp_memory_read")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(
                    "SELECT count(*) FROM session.raw_archive_search_entry"
                )
            conn.execute("ROLLBACK")

        with connections["session"].cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM session.raw_archive_search_entry "
                "WHERE session_id=%s AND sequence=999",
                [str(session.id)],
            )
            assert cursor.fetchone()[0] == 0

    def _legacy_record(
        self, store, tenant_id, user_id, session_id, sequence, kind, payload
    ):
        draft = RawArchiveDraft.create(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            run_id="run-backfill",
            actor_kind="main_assistant",
            role="member",
            kind=kind,
            payload=payload,
            now=datetime.now(UTC),
        )
        record_id = uuid4()
        key = f"raw/{tenant_id}/{session_id}/{record_id}/{draft.sha256}.json"
        store.put(key, draft.payload_bytes, "application/json")
        with connections["session"].cursor() as cursor:
            cursor.execute(
                "INSERT INTO session.raw_archive_record ("
                "id,tenant_id,user_id,session_id,run_id,sequence,actor_kind,actor_id,role,kind,"
                "object_key,sha256,byte_length,source,complete,integrity,staged_at,created_at,"
                "record_refs) VALUES (%s,%s,%s,%s,'run-backfill',%s,'main_assistant','main',"
                "'member',%s,%s,%s,%s,'raw_runtime',FALSE,'pending',%s,%s,'{}'::uuid[])",
                [
                    str(record_id), str(tenant_id), str(user_id), str(session_id), sequence,
                    kind, key, draft.sha256, len(draft.payload_bytes),
                    draft.now, draft.now,
                ],
            )
            cursor.execute("SELECT complete_raw_archive_record(%s)", [str(record_id)])
        return LegacyRecordRef(record_id=record_id, key=key)


class TestControlPlaneRoleProvisioning:
    def test_preparer_provisions_initdb_roles_before_migrations(self) -> None:
        db = connections["default"].settings_dict
        db_name = f"test_sextans_role_prep_{uuid4().hex[:12]}"
        admin_dsn = (
            f"host={db['HOST']} port={db['PORT']} dbname=postgres "
            f"user={db['USER']} password={db['PASSWORD']}"
        )
        db_dsn = (
            f"host={db['HOST']} port={db['PORT']} dbname={db_name} "
            f"user={db['USER']} password={db['PASSWORD']}"
        )
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "DJANGO_DEBUG": "true",
            "POSTGRES_HOST": str(db["HOST"]),
            "POSTGRES_PORT": str(db["PORT"]),
            "POSTGRES_DB": db_name,
            "POSTGRES_USER": str(db["USER"]),
            "POSTGRES_PASSWORD": str(db["PASSWORD"]),
            "POSTGRES_TEST_DB": db_name,
            "PYTHONPATH": os.pathsep.join(sys.path),
        }
        script = (
            "import django; "
            "django.setup(); "
            "from django.db import connections; "
            "from services.control_plane_test_database import "
            "ControlPlaneTestDatabasePreparer; "
            "ControlPlaneTestDatabasePreparer().prepare(include_memory=True); "
            "connections.close_all()"
        )
        try:
            subprocess.run([sys.executable, "-c", script], env=env, check=True, timeout=120)
            with psycopg.connect(db_dsn, autocommit=True) as conn:
                roles = {
                    row[0]
                    for row in conn.execute(
                        "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                        (["agent_runtime", "mcp_memory", "mcp_memory_read"],),
                    ).fetchall()
                }
                assert roles == {"agent_runtime", "mcp_memory", "mcp_memory_read"}

                conn.execute("BEGIN")
                conn.execute("SET LOCAL ROLE agent_runtime")
                conn.execute(
                    "INSERT INTO session.raw_archive_search_entry ("
                    "record_id,tenant_id,user_id,session_id,actor_kind,actor_id,role,kind,"
                    "sequence,content_text,tsv_bigram,sha256,byte_length,created_at) VALUES ("
                    "gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),"
                    "'main_assistant','main','member','tool.result',"
                    "1,'role prep',to_tsvector('simple','role'),%s,4,now())",
                    ("d" * 64,),
                )
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute("DELETE FROM session.raw_archive_search_entry")
                conn.execute("ROLLBACK")

                conn.execute("BEGIN")
                conn.execute("SET LOCAL ROLE mcp_memory")
                conn.execute("SELECT count(*) FROM session.raw_archive_search_entry").fetchone()
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(
                        "INSERT INTO session.raw_archive_search_entry DEFAULT VALUES"
                    )
                conn.execute("ROLLBACK")

                conn.execute("BEGIN")
                conn.execute("SET LOCAL ROLE mcp_memory_read")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute("SELECT count(*) FROM session.raw_archive_search_entry")
                conn.execute("ROLLBACK")
        finally:
            with psycopg.connect(admin_dsn, autocommit=True) as admin:
                admin.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')


class TestRawArchiveSearchEntryComposition:
    def test_entry_composes_candidate_without_duplicating_shared_fields(self) -> None:
        candidate = RawArchiveSearchCandidate(
            record_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            session_id=uuid4(),
            sequence=42,
            actor_kind="main_assistant",
            actor_id="main",
            role="user",
            kind="user.input",
            object_key="raw/key",
            sha256="a" * 64,
            byte_length=12,
            created_at=datetime.now(UTC),
        )
        entry = RawArchiveSearchIndexPolicy().entry_for(candidate, "完整原文")
        assert entry is not None
        assert entry.candidate is candidate
        assert entry.content_text == "完整原文"
        field_names = {f.name for f in dataclasses.fields(entry)}
        assert field_names == {"candidate", "content_text", "document_tokens"}
        for name in (
            "record_id",
            "tenant_id",
            "user_id",
            "session_id",
            "actor_kind",
            "actor_id",
            "role",
            "kind",
            "sequence",
            "sha256",
            "byte_length",
            "created_at",
        ):
            assert getattr(entry, name) == getattr(candidate, name)
