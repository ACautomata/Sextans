from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from adapter.db.artifact_repository import DjangoArtifactRepository
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import Artifact as ArtifactRow
from adapter.db.session.models import AuditLog as AuditLogRow
from adapter.db.session.models import Session as SessionRow
from adapter.events.consumer import EventConsumer
from application.artifact.use_case import RecordArtifact
from application.session.model import Session
from django.contrib.auth.hashers import make_password
from django.test import Client
from sextans.contracts import HandoffDraft, SSEEvent, SSEEventType
from testsupport.historical_stage_fixture import HistoricalStageFixture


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


FORMULATION_PAYLOAD = {
    "candidates": [
        {
            "name": "高镍三元电解液候选配方 A",
            "components": [
                {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
                {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
                {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
            ],
            "process_params": {"temperature_c": 45, "water_content_ppm": 12},
            "validation_report": {
                "passed": True,
                "rules_checked": 10,
                "errors": 0,
                "warnings": 0,
                "findings": [
                    {
                        "rule_key": "ratio.sum",
                        "description": "配方各组分配比之和应为 1",
                        "category": "ratio",
                        "severity": "error",
                        "passed": True,
                        "message": "配比之和为 1.00，符合要求",
                    }
                ],
            },
            "rationale": "",
        }
    ]
}


class TestFormulationArtifact:
    def create_tenant(self) -> TenantRow:
        return TenantRow.objects.using("default").create(
            name="演示租户", slug=f"demo-{uuid4().hex[:8]}"
        )

    def create_user(self, role: str = "member", tenant: TenantRow | None = None) -> UserRow:
        tenant = tenant or self.create_tenant()
        return UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"user-{uuid4().hex[:8]}",
            role=role,
            email=f"{uuid4().hex[:6]}@example.com",
            password_hash=make_password("demo1234"),
        )

    def login_client(self, client: Client, user: UserRow) -> None:
        session = client.session
        session["user_id"] = str(user.id)
        session.save()

    def create_session_row(
        self,
        user: UserRow,
        *,
        legacy: bool = True,
        stage: str = "formulation",
        depth: int = 0,
        parent_session_id: UUID | None = None,
        handoff_id: UUID | None = None,
        status: str = "active",
        title: str = "高镍三元电解液配方筛查",
    ) -> Session:
        session = Session(
            id=uuid4(),
            tenant_id=user.tenant_id,
            user_id=user.id,
            stage=stage if legacy else None,
            kind="legacy_stage" if legacy else "research_task",
            title=title,
            status=status,
            depth=depth,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            parent_session_id=parent_session_id,
            handoff_id=handoff_id,
        )
        DjangoSessionRepository().add(session)
        return session

    def seed_formulation_artifact(self, session: Session) -> UUID:
        artifact = HistoricalStageFixture(session).artifact(
            session,
            artifact_type="formulation_candidates",
            title="候选配方：高镍三元电解液候选配方 A",
            summary="高镍三元电解液候选配方 A 通过 10 条规则校验",
            payload=FORMULATION_PAYLOAD,
        )
        return artifact.id

    def patch_json(self, client: Client, url: str, payload: dict):
        return client.patch(url, data=json.dumps(payload), content_type="application/json")

    def post_json(self, client: Client, url: str, payload: dict | None = None, **extra):
        return client.post(
            url,
            data=json.dumps(payload or {}),
            content_type="application/json",
            **extra,
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_formulation_candidates_event_persists_artifact_with_rule_report(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        artifact_id = uuid4()
        redis = FakeRedis()
        audit = FakeAudit()
        consumer = EventConsumer(group="test-group", client=redis, audit=audit, claim_idle_ms=0)
        event = SSEEvent(
            id="e-formulation-art-1",
            type=SSEEventType.ARTIFACT_CREATED,
            session_id=str(session.id),
            data={
                "schema_version": "1",
                "tenant_id": str(session.tenant_id),
                "artifact_id": str(artifact_id),
                "artifact_type": "formulation_candidates",
                "title": "候选配方：高镍三元电解液候选配方 A",
                "summary": "高镍三元电解液候选配方 A 通过 10 条规则校验",
                "payload": FORMULATION_PAYLOAD,
                "refs": [str(artifact_id)],
                "tool_call_id": "call-validate",
            },
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        redis.add(f"session:{session.id}:events", "1-0", {"event": event.model_dump_json()})

        assert consumer.poll_once(block_ms=0) == 1

        row = ArtifactRow.objects.using("session").get(id=artifact_id)
        assert row.artifact_type == "formulation_candidates"
        assert row.status == "pending_review"
        candidate = row.payload["candidates"][0]
        assert candidate["components"][0]["ratio"] == 0.3
        assert candidate["process_params"]["water_content_ppm"] == 12
        assert candidate["validation_report"]["passed"] is True
        assert candidate["validation_report"]["findings"][0]["rule_key"] == "ratio.sum"
        assert [entry.action for entry in audit.entries] == ["artifact.created"]
        assert audit.entries[0].detail["artifact_type"] == "formulation_candidates"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_formulation_artifact_confirm_edit_reject_through_api(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        artifact_id = (
            RecordArtifact(DjangoArtifactRepository())
            .execute(
                tenant_id=session.tenant_id,
                session_id=session.id,
                artifact_id=uuid4(),
                artifact_type="formulation_candidates",
                title="候选配方",
                summary="规则校验",
                payload=FORMULATION_PAYLOAD,
            )
            .id
        )
        client = Client()
        self.login_client(client, member)
        url = f"/api/sessions/{session.id}/artifacts/{artifact_id}"

        listed = client.get(f"/api/sessions/{session.id}/artifacts")
        assert listed.status_code == 200
        item = listed.json()["artifacts"][0]
        assert item["artifact_type"] == "formulation_candidates"
        assert item["payload"]["candidates"][0]["validation_report"]["rules_checked"] == 10

        confirmed = self.patch_json(client, url, {"action": "confirm"})
        assert confirmed.status_code == 200
        assert confirmed.json()["artifact"]["status"] == "approved"

        edited_payload = json.loads(json.dumps(FORMULATION_PAYLOAD))
        edited_payload["candidates"][0]["components"][0]["ratio"] = 0.25
        edited_payload["candidates"][0]["process_params"]["temperature_c"] = 40
        edited = self.patch_json(client, url, {"action": "edit", "payload": edited_payload})
        assert edited.status_code == 200
        assert (
            edited.json()["artifact"]["payload"]["candidates"][0]["components"][0]["ratio"] == 0.25
        )
        revision_id = UUID(edited.json()["artifact"]["id"])
        row = ArtifactRow.objects.using("session").get(id=artifact_id)
        assert row.payload["candidates"][0]["process_params"]["temperature_c"] == 45
        revision = ArtifactRow.objects.using("session").get(id=revision_id)
        assert revision.payload["candidates"][0]["process_params"]["temperature_c"] == 40
        assert revision.revision == 2
        assert revision.supersedes_artifact_id == artifact_id

        rejected = self.patch_json(
            client, f"/api/sessions/{session.id}/artifacts/{revision_id}", {"action": "reject"}
        )
        assert rejected.status_code == 200
        assert rejected.json()["artifact"]["status"] == "rejected"
        actions = list(
            AuditLogRow.objects.using("session")
            .filter(resource_id__in=[artifact_id, revision_id])
            .order_by("created_at")
            .values_list("action", flat=True)
        )
        assert actions == ["artifact.confirmed", "artifact.edited", "artifact.rejected"]

    @pytest.mark.django_db(databases=["default", "session"])
    def test_formulation_edit_rejects_ratio_outside_unit_interval(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        artifact_id = (
            RecordArtifact(DjangoArtifactRepository())
            .execute(
                tenant_id=session.tenant_id,
                session_id=session.id,
                artifact_id=uuid4(),
                artifact_type="formulation_candidates",
                title="候选配方",
                summary="规则校验",
                payload=FORMULATION_PAYLOAD,
            )
            .id
        )
        client = Client()
        self.login_client(client, member)
        url = f"/api/sessions/{session.id}/artifacts/{artifact_id}"

        for ratio in (-0.1, 1.2, "half"):
            payload = json.loads(json.dumps(FORMULATION_PAYLOAD))
            payload["candidates"][0]["components"][0]["ratio"] = ratio
            response = self.patch_json(client, url, {"action": "edit", "payload": payload})
            assert response.status_code == 400
            assert response.json()["code"] == "INVALID_INPUT"
        row = ArtifactRow.objects.using("session").get(id=artifact_id)
        assert row.status == "pending_review"
        assert row.payload["candidates"][0]["components"][0]["ratio"] == 0.30

        payload = json.loads(json.dumps(FORMULATION_PAYLOAD))
        payload["candidates"][0]["components"][0]["ratio"] = 0
        ok = self.patch_json(client, url, {"action": "edit", "payload": payload})
        assert ok.status_code == 200

    @pytest.mark.django_db(databases=["default", "session"])
    def test_formulation_artifact_is_read_only_for_downstream_material_session(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        upstream = self.create_session_row(member, stage="formulation")
        artifact_id = self.seed_formulation_artifact(upstream)
        client = Client()
        self.login_client(client, member)

        draft = HandoffDraft(
            from_stage="formulation",
            to_stage="material",
            prompt="基于上游候选配方编写实验方案。",
            payload={
                "formulation": {
                    "components": FORMULATION_PAYLOAD["candidates"][0]["components"],
                    "process_params": FORMULATION_PAYLOAD["candidates"][0]["process_params"],
                },
                "validation_report": FORMULATION_PAYLOAD["candidates"][0]["validation_report"],
                "evidence_refs": ["P-1"],
            },
            artifact_refs=[str(artifact_id)],
            suggested_skills=["material_writing"],
        )
        handoff, downstream = HistoricalStageFixture(upstream).handoff(upstream, draft)
        downstream_id = downstream.id
        assert handoff.status == "confirmed"
        assert downstream.stage == "material"

        context = client.get(f"/api/sessions/{downstream_id}/handoff-context")
        assert context.status_code == 200
        artifacts = context.json()["artifacts"]
        assert [a["id"] for a in artifacts] == [str(artifact_id)]
        assert artifacts[0]["artifact_type"] == "formulation_candidates"
        assert artifacts[0]["payload"]["candidates"][0]["validation_report"]["passed"] is True

        referenced = client.get(f"/api/sessions/{downstream_id}/referenced-artifacts/{artifact_id}")
        assert referenced.status_code == 200
        assert referenced.json()["artifact"]["id"] == str(artifact_id)

        SessionRow.objects.using("session").filter(id=downstream_id).update(status="active")
        read_only = self.patch_json(
            client,
            f"/api/sessions/{downstream_id}/artifacts/{artifact_id}",
            {"action": "confirm"},
        )
        assert read_only.status_code == 409
