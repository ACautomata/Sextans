from __future__ import annotations

import asyncio
import logging
import os
from unittest.mock import patch
from uuid import UUID, uuid4

from adapter.db.archive.search import DjangoRawArchiveSearchRepository
from adapter.storage.archive import InMemoryRawObjectStore
from application.archive.search import RawArchiveSearchIndexPolicy
from application.archive.use_case import BackfillRawArchiveSearch
from psycopg_pool import AsyncConnectionPool
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.model import ArchiveActor, ArchiveDraft
from runtime.app.archive.postgres import PostgresArchiveRecorder
from runtime.app.config import Settings


class AsyncMemoryObjects:
    def __init__(self) -> None:
        self.inner = InMemoryRawObjectStore()

    async def put(self, key, data, content_type):
        self.inner.put(key, data, content_type)

    async def get(self, key):
        return self.inner.get(key)

    async def promote(self, staging_key, final_key):
        self.inner.promote(staging_key, final_key)

    async def discard_staging(self, key):
        return self.inner.discard_staging(key)


class TestRuntimeArchiveSearchWrite:
    async def test_recorder_indexes_completed_canonical_and_skips_snapshot(self) -> None:
        base_url = Settings.from_env().database_url.replace(
            "/sextans", "/" + os.environ["POSTGRES_TEST_DB"]
        )
        settings = Settings(
            database_url=base_url,
            redis_url="redis://localhost",
            internal_jwt_secret="test",
            llm=Settings.from_env().llm,
        )
        pool = AsyncConnectionPool(settings.conninfo("session"), open=False)
        await pool.open()
        objects = AsyncMemoryObjects()
        recorder = PostgresArchiveRecorder(pool, objects)
        actor = ArchiveActor(str(uuid4()), str(uuid4()), str(uuid4()), "run-rt-search")
        canonical = ArchiveDraft.create(
            actor=actor,
            kind="tool.result",
            payload={"note": "负极石墨包覆工艺温度控制在八百度"},
        )
        snapshot = ArchiveDraft.create(
            actor=actor,
            kind="model.request",
            payload={"messages": [{"content": "包覆工艺 快照独占污染词"}]},
        )
        try:
            first = await recorder.append(canonical)
            await recorder.append(snapshot)
            await recorder.append(canonical)
            async with pool.connection() as connection:
                cursor = await connection.execute(
                    "SELECT record_id, sequence, sha256, tenant_id FROM "
                    "session.raw_archive_search_entry WHERE session_id = %s",
                    (UUID(actor.session_id),),
                )
                rows = await cursor.fetchall()
                cursor2 = await connection.execute(
                    "SELECT count(*) FROM session.raw_archive_search_entry "
                    "WHERE session_id = %s AND tsv_bigram @@ to_tsquery('simple', %s)",
                    (UUID(actor.session_id), "'包覆' | '覆工' | '工艺'"),
                )
                hits = (await cursor2.fetchone())[0]
        finally:
            await pool.close()
        assert rows == [
            (first.record_id, 1, canonical.sha256, UUID(actor.tenant_id))
        ]
        assert snapshot.id != first.record_id and hits == 1

    async def test_search_insert_failure_keeps_canonical_and_backfills(
        self, caplog
    ) -> None:
        base_url = Settings.from_env().database_url.replace(
            "/sextans", "/" + os.environ["POSTGRES_TEST_DB"]
        )
        settings = Settings(
            database_url=base_url,
            redis_url="redis://localhost",
            internal_jwt_secret="test",
            llm=Settings.from_env().llm,
        )
        pool = AsyncConnectionPool(settings.conninfo("session"), open=False)
        await pool.open()
        objects = AsyncMemoryObjects()
        recorder = PostgresArchiveRecorder(pool, objects)
        capture = ArchiveCapture(recorder)
        state = {
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "session_id": str(uuid4()),
            "run_id": "run-search-fail",
            "request_id": "req-search-fail",
            "role": "member",
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        missing_sql = (
            "INSERT INTO session.raw_archive_search_entry_missing DEFAULT VALUES"
        )
        try:
            with (
                patch.object(recorder, "_SEARCH_INSERT", missing_sql),
                caplog.at_level(logging.WARNING, logger="runtime.app.archive.postgres"),
            ):
                appended = await capture.append(
                    state, "model.response", {"note": "电导率缺口回填证据十二毫西门子"}
                )
            assert appended is not None
            record_id = appended.record_id
            assert any(
                rec.levelno == logging.WARNING and "backfill" in rec.getMessage()
                for rec in caplog.records
            )

            async with pool.connection() as connection:
                cursor = await connection.execute(
                    "SELECT complete, integrity, sequence FROM raw_archive_record "
                    "WHERE id = %s",
                    (record_id,),
                )
                row = await cursor.fetchone()
                assert row is not None and row[0] is True and row[1] == "complete"
                cursor = await connection.execute(
                    "SELECT count(*) FROM session.raw_archive_search_entry "
                    "WHERE record_id = %s",
                    (record_id,),
                )
                assert (await cursor.fetchone())[0] == 0

            records = await recorder.list_records(UUID(state["session_id"]))
            assert [rec.id for rec in records] == [record_id]
            assert records[0].payload["note"] == "电导率缺口回填证据十二毫西门子"

            backfill = BackfillRawArchiveSearch(
                repository=DjangoRawArchiveSearchRepository(),
                objects=objects.inner,
                policy=RawArchiveSearchIndexPolicy(),
            )
            await asyncio.to_thread(backfill.execute)
            async with pool.connection() as connection:
                cursor = await connection.execute(
                    "SELECT count(*) FROM session.raw_archive_search_entry "
                    "WHERE record_id = %s AND tsv_bigram @@ "
                    "to_tsquery('simple', %s)",
                    (record_id, "'缺口' | '回填'"),
                )
                assert (await cursor.fetchone())[0] == 1
        finally:
            await pool.close()
