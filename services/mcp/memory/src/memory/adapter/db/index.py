from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from sextans_contracts import ActorKind
from sextans_contracts.memory import DeclarativeMemoryEvent, MemoryIndexRevision

from memory.adapter.db.postgres import PostgresHotNoteRepository
from memory.application.hotnote.model import ActorIdentity
from memory.application.index.access import MemoryAuthorization
from memory.application.index.model import (
    MemoryIndexConflict,
    MemoryIndexForbidden,
    MemoryIndexNotFound,
    RawRecordReference,
)


class PostgresMemoryIndexRepository:
    """Atomic reference validation, version append and declarative event insert."""

    def __init__(self, hot_notes: PostgresHotNoteRepository) -> None:
        self._pool = hot_notes.pool

    async def get(self, tenant_id: UUID, session_id: UUID, index_id: UUID):
        async with self._pool.connection() as conn:
            row = await self._one(conn, tenant_id, session_id, index_id=index_id)
        return self._revision(row) if row else None

    async def by_idempotency_key(self, tenant_id: UUID, session_id: UUID, key: str):
        async with self._pool.connection() as conn:
            row = await self._one(conn, tenant_id, session_id, key=key)
        return self._revision(row) if row else None

    async def append(
        self,
        revision: MemoryIndexRevision,
        event: DeclarativeMemoryEvent,
        *,
        owner_id: UUID,
        actor_role: str,
    ):
        refs = [ref.record_id for ref in revision.record_refs]
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute("SET LOCAL statement_timeout = '2s'")
            for key, value in (
                ("sextans.tenant_id", str(revision.tenant_id)),
                ("sextans.session_id", str(revision.session_id)),
                ("sextans.actor_id", str(revision.actor_id)),
                ("sextans.role", revision.actor_role),
            ):
                await conn.execute("SELECT set_config(%s,%s,true)", (key, value))
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (str(revision.session_id), revision.idempotency_key),
            )
            existing_row = await self._one(
                conn,
                revision.tenant_id,
                revision.session_id,
                key=revision.idempotency_key,
            )
            if existing_row is not None:
                existing = self._revision(existing_row)
                if existing.actor_id != revision.actor_id and actor_role != "admin":
                    raise MemoryIndexForbidden("idempotency key belongs to another actor")
                if existing.content_sha256 != revision.content_sha256:
                    raise MemoryIndexConflict("idempotency key has different content")
                return existing
            cursor = await conn.execute(
                "SELECT * FROM mcp_memory.memory_index_revision "
                "WHERE tenant_id=%s AND session_id=%s AND index_id=%s "
                "ORDER BY version DESC LIMIT 1",
                (revision.tenant_id, revision.session_id, revision.index_id),
            )
            latest = await cursor.fetchone()
            actual = latest["version"] if latest else 0
            if actual != revision.version - 1:
                return None
            await self._validate_refs(
                conn, revision, refs, owner_id=owner_id, actor_role=actor_role
            )
            await conn.execute(
                """INSERT INTO mcp_memory.memory_index_revision (
                index_id,tenant_id,session_id,version,idempotency_key,reason,summary,tags,
                record_refs,content_sha256,user_id,actor_id,actor_kind,actor_role,created_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s,%s,%s,%s)""",
                (
                    revision.index_id,
                    revision.tenant_id,
                    revision.session_id,
                    revision.version,
                    revision.idempotency_key,
                    revision.reason,
                    revision.summary,
                    json.dumps(revision.tags, ensure_ascii=False),
                    json.dumps(
                        [ref.model_dump(mode="json") for ref in revision.record_refs],
                        ensure_ascii=False,
                    ),
                    revision.content_sha256,
                    revision.user_id,
                    revision.actor_id,
                    revision.actor_kind,
                    revision.actor_role,
                    revision.created_at,
                ),
            )
            await conn.execute(
                """INSERT INTO mcp_memory.memory_event (
                event_id,tenant_id,session_id,event_type,version,revision_id,index_id,actor_id,data,created_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)""",
                (
                    event.event_id,
                    revision.tenant_id,
                    revision.session_id,
                    event.type,
                    event.version,
                    None,
                    revision.index_id,
                    event.actor_id,
                    json.dumps(event.model_dump(mode="json"), ensure_ascii=False),
                    event.created_at,
                ),
            )
        return revision

    async def _validate_refs(
        self, conn, revision, refs: list[UUID], *, owner_id: UUID, actor_role: str
    ) -> None:
        cursor = await conn.execute(
            """SELECT id,tenant_id,session_id,user_id,kind,sequence,sha256,role,
                      complete,actor_kind,actor_id,completed_at
               FROM session.raw_archive_record WHERE id = ANY(%s)
               ORDER BY sequence""",
            (refs,),
        )
        rows = await cursor.fetchall()
        if len(rows) != len(refs):
            raise MemoryIndexNotFound("one or more raw references do not exist")
        by_id = {row["id"]: row for row in rows}
        for reference in revision.record_refs:
            row = by_id[reference.record_id]
            raw = RawRecordReference(
                **{key: row[key] for key in RawRecordReference.__dataclass_fields__}
            )
            teammate_id = None
            raw_teammate_id = ActorKind.teammate_id_from_actor_id(revision.actor_id)
            if ActorKind.is_teammate(revision.actor_kind) and raw_teammate_id is not None:
                try:
                    teammate_id = UUID(raw_teammate_id)
                except ValueError:
                    teammate_id = None
            identity = ActorIdentity(
                tenant_id=revision.tenant_id,
                user_id=revision.user_id,
                session_id=revision.session_id,
                role=actor_role,
                actor_kind=revision.actor_kind,
                actor_id=revision.actor_id,
                teammate_id=teammate_id,
            )
            raw.authorize(
                MemoryAuthorization(),
                identity,
                tenant_id=revision.tenant_id,
                session_id=revision.session_id,
                owner_id=owner_id,
                write=True,
            )
            if (raw.kind, raw.sequence, raw.sha256, raw.role) != (
                reference.kind,
                reference.sequence,
                reference.sha256,
                reference.role,
            ):
                raise MemoryIndexConflict("raw reference changed")

    async def _one(self, conn, tenant_id: UUID, session_id: UUID, *, index_id=None, key=None):
        where = "index_id=%s" if index_id is not None else "idempotency_key=%s"
        value = index_id if index_id is not None else key
        cursor = await conn.execute(
            "SELECT * FROM mcp_memory.memory_index_revision "
            f"WHERE tenant_id=%s AND session_id=%s AND {where} "
            "ORDER BY version DESC LIMIT 1",
            (tenant_id, session_id, value),
        )
        return await cursor.fetchone()

    @staticmethod
    def _revision(row: dict[str, Any]) -> MemoryIndexRevision:
        return MemoryIndexRevision(**row)


class PostgresRawReferenceRepository:
    def __init__(self, hot_notes: PostgresHotNoteRepository) -> None:
        self._pool = hot_notes.pool

    async def load(self, record_id: UUID) -> RawRecordReference | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """SELECT id,tenant_id,session_id,user_id,kind,sequence,sha256,role,
                          complete,actor_kind,actor_id
                   FROM session.raw_archive_record
                   WHERE id=%s AND complete=TRUE AND completed_at IS NOT NULL""",
                (record_id,),
            )
            row = await cursor.fetchone()
        return RawRecordReference(**row) if row else None
