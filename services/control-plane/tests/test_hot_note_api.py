from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
import redis.asyncio as aioredis
from adapter.db.archive.models import RawArchiveRecord
from adapter.db.hotnote.repository import DjangoHotNoteReadRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.events.redis_stream import RedisEventStreamReader
from application.session.model import Session
from django.conf import settings
from django.db import connections
from django.test import Client
from memory.adapter.db.postgres import PostgresHotNoteRepository
from memory.application.hotnote.model import HotNoteAggregate
from runtime.app.events import RedisEventWriter
from sextans.common import SessionEventStream
from sextans.contracts import SSEEvent, SSEEventType
from sextans.contracts.memory import HotNoteContent
from testsupport.rbac_fixtures import tenants, users

from services.control_plane_test_database import ControlPlaneTestDatabase


class TestHotNoteApi:
    def create_session_row(self, user):
        session = Session.create(
            tenant_id=user.tenant_id, user_id=user.id, title="记忆测试", now=datetime.now(UTC)
        )
        DjangoSessionRepository().add(session)
        return session

    async def append_revision(self, session, author_id, goal: str):
        db = settings.DATABASES["session"]
        conninfo = (
            f"host={db['HOST']} port={db['PORT']} dbname={db['NAME']} "
            f"user={ControlPlaneTestDatabase.memory_role} "
            f"password={ControlPlaneTestDatabase.memory_role_password} "
            "options='-c search_path=mcp_memory'"
        )
        repository = await PostgresHotNoteRepository.connect(conninfo)
        try:
            current = await repository.current(session.tenant_id, session.id)
            revision, event = HotNoteAggregate(current).revise(
                tenant_id=session.tenant_id,
                session_id=session.id,
                author_id=author_id,
                expected_version=current.version if current else 0,
                content=HotNoteContent(goal=goal, hotspots=["Agent 当前热点"]),
                now=datetime.now(UTC),
            )
            assert await repository.append(revision, event) is not None
        finally:
            await repository.close()

    @pytest.fixture(autouse=True)
    def clean_memory_rows(self, django_db_blocker):
        with django_db_blocker.unblock(), connections["session"].cursor() as cursor:
            cursor.execute(
                "TRUNCATE mcp_memory.hot_note_current, "
                "mcp_memory.memory_event, mcp_memory.hot_note_revision"
            )
        yield

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_control_plane_exposes_current_and_history_with_real_user_rbac(self) -> None:
        tenant = tenants.create()
        owner = users.create("member", tenant)
        viewer = users.create("viewer", tenant)
        other_member = users.create("member", tenant)
        outsider = users.create("member")
        session = self.create_session_row(owner)
        asyncio.run(self.append_revision(session, owner.id, "第一版目标"))
        asyncio.run(self.append_revision(session, owner.id, "第二版目标"))

        client = Client()
        users.login(client, viewer)
        current = client.get(f"/api/sessions/{session.id}/hot-note")
        assert current.status_code == 200
        assert current.json()["version"] == 2
        assert current.json()["note"]["content"]["goal"] == "第二版目标"
        assert current.json()["note"]["provenance"] == "agent_summary"
        history = client.get(f"/api/sessions/{session.id}/hot-note/history")
        assert [item["version"] for item in history.json()["versions"]] == [2, 1]
        assert history.json()["versions"][1]["content"]["goal"] == "第一版目标"

        users.login(client, other_member)
        assert client.get(f"/api/sessions/{session.id}/hot-note").status_code == 403
        assert client.get(f"/api/sessions/{session.id}/hot-note/history").status_code == 403
        users.login(client, outsider)
        assert client.get(f"/api/sessions/{session.id}/hot-note").status_code == 404

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_hot_note_sse_replay_returns_same_version_after_disconnect(self, redis_client) -> None:
        tenant = tenants.create()
        owner = users.create("member", tenant)
        session = self.create_session_row(owner)
        asyncio.run(self.append_revision(session, owner.id, "可重放目标"))
        note = DjangoHotNoteReadRepository().current(tenant.id, session.id)
        assert note is not None
        event = SSEEvent(
            id=str(note.revision_id),
            type=SSEEventType.MEMORY_HOT_NOTE_UPDATED,
            session_id=str(session.id),
            created_at=note.created_at,
            data={
                "version": note.version,
                "revision_id": str(note.revision_id),
                "content_sha256": note.content_sha256,
                "note": note.model_dump(mode="json"),
                "provenance": "agent_summary",
            },
        )

        async def replay_twice() -> None:
            writer = RedisEventWriter(settings.REDIS_URL)
            try:
                entry_id = await writer.emit(session.id, event.type, event.data)
                reader = RedisEventStreamReader()
                first = reader.read_after(session.id, "0-0", block_ms=1)
                replay_id, first_event = await anext(first)
                await first.aclose()
                assert replay_id == entry_id
                # Disconnect after one frame; Last-Event-ID stays before that frame.
                reconnected = reader.read_after(session.id, "0-0", block_ms=1)
                replayed_id, replayed_event = await anext(reconnected)
                await reconnected.aclose()
                assert replayed_id == entry_id
                assert first_event.model_dump(mode="json") == replayed_event.model_dump(mode="json")
                assert replayed_event.data["version"] == note.version
                assert replayed_event.data["note"]["content_sha256"] == note.content_sha256
                frame = f"id: {replayed_id}\ndata: {replayed_event.model_dump_json()}\n\n"
                assert "memory.hot_note.updated" in frame
                await aioredis.from_url(settings.REDIS_URL).delete(
                    SessionEventStream.key(session.id)
                )
            finally:
                await writer.close()

        asyncio.run(replay_twice())

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_hot_note_api_preserves_raw_archive_hash(self) -> None:
        tenant = tenants.create()
        owner = users.create("member", tenant)
        session = self.create_session_row(owner)
        record = RawArchiveRecord.objects.using("session").create(
            tenant_id=tenant.id,
            user_id=owner.id,
            session_id=session.id,
            run_id="run-original",
            sequence=1,
            kind="user.input",
            payload_text='{"original":true}',
            sha256="a" * 64,
            byte_length=17,
            complete=True,
            integrity="complete",
            staged_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
            created_at=datetime.now(UTC),
        )
        before = (record.id, record.sha256, record.payload_text)
        asyncio.run(self.append_revision(session, owner.id, "不改写原始事实"))
        record.refresh_from_db(using="session")
        assert (record.id, record.sha256, record.payload_text) == before
