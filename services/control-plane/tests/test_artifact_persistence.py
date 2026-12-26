from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import Artifact as ArtifactRow
from adapter.db.session.models import Message as MessageRow
from adapter.events.consumer import EventConsumer
from application.session.model import Session
from sextans.contracts import SSEEvent, SSEEventType


class FakeRedis:
    def __init__(self) -> None:
        self.unread: dict[str, list[tuple[str, dict]]] = {}
        self.registry: dict[str, float] = {}

    def add(self, key: str, entry_id: str, fields: dict) -> None:
        self.unread.setdefault(key, []).append((entry_id, fields))
        self.registry[key] = float("inf")

    def scan_iter(self, match: str | None = None):
        return list(self.unread.keys())

    def zadd(self, name: str, mapping: dict[str, float]) -> int:
        self.registry.update(mapping)
        return len(mapping)

    def zremrangebyscore(self, name: str, min: float | str, max: float | str) -> int:
        return 0

    def zrangebyscore(self, name: str, min: float | str, max: float | str) -> list[str]:
        return list(self.registry)

    def zrem(self, name: str, *members: str) -> int:
        for member in members:
            self.registry.pop(member, None)
        return len(members)

    def exists(self, key: str) -> int:
        return int(key in self.registry)

    def xgroup_create(self, key: str, group: str, id: str = "0", mkstream: bool = False):
        return True

    def xreadgroup(self, group, consumer, streams, count=None, block=None):
        response = []
        for key in streams:
            entries = self.unread.pop(key, [])
            if entries:
                response.append((key, entries))
        return response

    def xautoclaim(self, key, group, consumer, min_idle_time, start_id="0-0", count=None):
        return ("0-0", [], [])

    def xack(self, key: str, group: str, *ids: str) -> int:
        return len(ids)


class FakeAudit:
    def __init__(self) -> None:
        self.entries: list[Any] = []

    def record(self, **kwargs) -> None:
        self.entries.append(SimpleNamespace(**kwargs))


class TestArtifactPersistence:
    def make_session(self) -> Session:
        tenant = TenantRow.objects.using("default").create(
            name="演示租户", slug=f"demo-{uuid4().hex[:8]}"
        )
        user = UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"user-{uuid4().hex[:8]}",
            role="member",
            password_hash="not-a-real-hash",
        )
        session = Session.create(
            tenant_id=tenant.id,
            user_id=user.id,
            title="分子筛查",
            now=datetime.now(UTC),
        )
        DjangoSessionRepository().add(session)
        return session

    def make_event(
        self, session: Session, event_type: SSEEventType, data: dict[str, Any], event_id: str
    ) -> SSEEvent:
        return SSEEvent(
            id=event_id,
            type=event_type,
            session_id=str(session.id),
            data=data,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    def artifact_data(self, session: Session, artifact_id: UUID) -> dict[str, Any]:
        return {
            "schema_version": "1",
            "tenant_id": str(session.tenant_id),
            "artifact_id": str(artifact_id),
            "artifact_type": "molecule_candidates",
            "title": "候选分子（2 个）",
            "summary": "已按 2 个候选分子排序，前列：M-002、M-001",
            "payload": {
                "candidates": [
                    {
                        "molecule_id": "M-002",
                        "name": "碳酸乙烯酯",
                        "rank": 1,
                        "rationale": "HOMO 能级 -7.1",
                    },
                    {
                        "molecule_id": "M-001",
                        "name": "1,3-丙烷磺酸内酯",
                        "rank": 2,
                        "rationale": "HOMO 能级 -6.8",
                    },
                ],
                "criteria": {"weights": {"homo_ev": -1.0}, "ranges": {}, "top_k": 10},
            },
            "refs": [str(artifact_id)],
            "tool_call_id": "call-rank",
        }

    def make_consumer(self) -> tuple[EventConsumer, FakeRedis, FakeAudit]:
        redis = FakeRedis()
        audit = FakeAudit()
        consumer = EventConsumer(group="test-group", client=redis, audit=audit, claim_idle_ms=0)
        return consumer, redis, audit

    @pytest.mark.django_db(databases=["default", "session"])
    def test_artifact_created_event_persists_artifact_row_and_audit(self) -> None:
        session = self.make_session()
        artifact_id = uuid4()
        consumer, redis, audit = self.make_consumer()
        stream = f"session:{session.id}:events"
        redis.add(
            stream,
            "1-0",
            {
                "event": self.make_event(
                    session,
                    SSEEventType.ARTIFACT_CREATED,
                    self.artifact_data(session, artifact_id),
                    "e-art-1",
                ).model_dump_json()
            },
        )

        assert consumer.poll_once(block_ms=0) == 1

        row = ArtifactRow.objects.using("session").get(id=artifact_id)
        assert row.tenant_id == session.tenant_id
        assert row.session_id == session.id
        assert row.artifact_type == "molecule_candidates"
        assert row.title == "候选分子（2 个）"
        assert row.summary.startswith("已按 2 个候选分子排序")
        assert row.payload["candidates"][0]["molecule_id"] == "M-002"
        assert row.status == "pending_review"
        assert row.object_key is None
        assert [entry.action for entry in audit.entries] == ["artifact.created"]
        assert audit.entries[0].resource_id == artifact_id
        assert audit.entries[0].detail["artifact_type"] == "molecule_candidates"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_artifact_created_redelivery_is_idempotent(self) -> None:
        session = self.make_session()
        artifact_id = uuid4()
        consumer, redis, audit = self.make_consumer()
        stream = f"session:{session.id}:events"
        event = self.make_event(
            session,
            SSEEventType.ARTIFACT_CREATED,
            self.artifact_data(session, artifact_id),
            "e-art-1",
        )
        redis.add(stream, "1-0", {"event": event.model_dump_json()})
        redis.add(stream, "2-0", {"event": event.model_dump_json()})

        assert consumer.poll_once(block_ms=0) == 2

        assert ArtifactRow.objects.using("session").filter(id=artifact_id).count() == 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_skill_activation_events_persist_system_messages_and_audit(self) -> None:
        session = self.make_session()
        consumer, redis, audit = self.make_consumer()
        stream = f"session:{session.id}:events"
        redis.add(
            stream,
            "1-0",
            {
                "event": self.make_event(
                    session,
                    SSEEventType.SKILL_ACTIVATED,
                    {
                        "schema_version": "1",
                        "tenant_id": str(session.tenant_id),
                        "skill_id": "formulation_screening",
                        "name": "配方筛查",
                        "action": "activated",
                        "active_skills": ["molecule_screening", "formulation_screening"],
                    },
                    "e-skill-1",
                ).model_dump_json()
            },
        )
        redis.add(
            stream,
            "2-0",
            {
                "event": self.make_event(
                    session,
                    SSEEventType.SKILL_DEACTIVATED,
                    {
                        "schema_version": "1",
                        "tenant_id": str(session.tenant_id),
                        "skill_id": "literature_search",
                        "name": "文献检索",
                        "action": "deactivated",
                        "active_skills": ["molecule_screening"],
                    },
                    "e-skill-2",
                ).model_dump_json()
            },
        )

        assert consumer.poll_once(block_ms=0) == 2

        messages = list(
            MessageRow.objects.using("session").filter(session_id=session.id).order_by("seq")
        )
        assert [m.role for m in messages] == ["system", "system"]
        assert messages[0].content == [{"type": "text", "text": "已启用能力：配方筛查"}]
        assert messages[0].skill_activations == [
            {"skill_id": "formulation_screening", "name": "配方筛查", "action": "activated"}
        ]
        assert messages[1].content == [{"type": "text", "text": "已停用能力：文献检索"}]
        assert messages[1].skill_activations == [
            {"skill_id": "literature_search", "name": "文献检索", "action": "deactivated"}
        ]
        assert [entry.action for entry in audit.entries] == ["skill.activated", "skill.deactivated"]
        assert audit.entries[0].detail["skill_id"] == "formulation_screening"
