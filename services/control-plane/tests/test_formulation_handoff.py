from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import OutboxEvent as OutboxEventRow
from adapter.db.session.models import Session as SessionRow
from application.session.model import Session
from django.contrib.auth.hashers import make_password
from django.test import Client
from sextans_contracts import HandoffDraft

FORMULATION_SKILLS = ["formulation_screening", "formulation_rules", "literature_search"]


def create_tenant() -> TenantRow:
    return TenantRow.objects.using("default").create(
        name="演示租户", slug=f"demo-{uuid4().hex[:8]}"
    )


def create_user(role: str = "member", tenant: TenantRow | None = None) -> UserRow:
    tenant = tenant or create_tenant()
    return UserRow.objects.using("default").create(
        tenant=tenant,
        username=f"user-{uuid4().hex[:8]}",
        role=role,
        email=f"{uuid4().hex[:6]}@example.com",
        password_hash=make_password("demo1234"),
    )


def login_client(client: Client, user: UserRow) -> None:
    session = client.session
    session["user_id"] = str(user.id)
    session.save()


def create_session_row(user: UserRow, *, stage: str = "molecule") -> Session:
    session = Session(
        id=uuid4(),
        tenant_id=user.tenant_id,
        user_id=user.id,
        stage=stage,
        title="高镍三元电解液添加剂筛查",
        status="active",
        depth=0,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    DjangoSessionRepository().add(session)
    return session


def post_json(client: Client, url: str, payload: dict | None = None, **extra):
    return client.post(
        url,
        data=json.dumps(payload or {}),
        content_type="application/json",
        **extra,
    )


def molecule_to_formulation_draft() -> HandoffDraft:
    return HandoffDraft(
        from_stage="molecule",
        to_stage="formulation",
        instruction="优先考虑成膜性能与成本",
        prompt="基于上游候选分子筛选满足高镍三元电解液要求的配方。",
        payload={
            "candidates": [
                {
                    "molecule_id": "M-001",
                    "smiles": "O=S1(=O)CCCO1",
                    "name": "1,3-丙烷磺酸内酯",
                    "properties": {"homo_ev": -7.1},
                    "rank": 1,
                    "rationale": "成膜性能好",
                }
            ],
            "criteria": {"weights": {"homo_ev": -1.0}},
            "evidence_refs": ["P-1"],
        },
        artifact_refs=[],
        suggested_skills=FORMULATION_SKILLS,
        redaction_notes=["凭据"],
    )


@pytest.mark.django_db(databases=["default", "session"])
def test_molecule_to_formulation_handoff_carries_typed_payload_and_suggested_skills() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    client = Client()
    login_client(client, member)

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.draft_handoff.return_value = molecule_to_formulation_draft()
        draft_response = post_json(
            client,
            f"/api/sessions/{session.id}/handoff/drafts",
            {"instruction": "优先考虑成膜性能与成本"},
        )
    assert draft_response.status_code == 201, draft_response.content
    handoff = draft_response.json()["handoff"]
    assert handoff["to_stage"] == "formulation"
    assert handoff["suggested_skills"] == FORMULATION_SKILLS
    assert handoff["payload"]["candidates"][0]["molecule_id"] == "M-001"

    confirmed = post_json(
        client,
        f"/api/sessions/{session.id}/handoffs/{handoff['handoff_id']}/confirm",
        {},
        HTTP_IDEMPOTENCY_KEY="molecule-formulation-1",
    )
    assert confirmed.status_code == 200, confirmed.content
    downstream = confirmed.json()["session"]
    assert downstream["stage"] == "formulation"
    assert downstream["depth"] == 1
    assert downstream["parent_session_id"] == str(session.id)
    assert downstream["status"] == "initializing"

    event = OutboxEventRow.objects.using("session").get(
        aggregate_id=UUID(handoff["handoff_id"])
    )
    assert event.event_type == "handoff.confirmed"
    assert event.payload["stage"] == "formulation"
    assert event.payload["to_session_id"] == downstream["id"]
    assert event.payload["suggested_skills"] == FORMULATION_SKILLS
    assert event.payload["payload"]["candidates"][0]["smiles"] == "O=S1(=O)CCCO1"
    assert event.payload["payload"]["criteria"] == {"weights": {"homo_ev": -1.0}}

    # The upstream session becomes read-only after handing off.
    blocked = post_json(client, f"/api/sessions/{session.id}/messages", {"content": "继续"})
    assert blocked.status_code == 409


@pytest.mark.django_db(databases=["default", "session"])
def test_confirm_rejects_invalid_molecule_to_formulation_payload() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    client = Client()
    login_client(client, member)

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.draft_handoff.return_value = molecule_to_formulation_draft()
        draft_response = post_json(client, f"/api/sessions/{session.id}/handoff/drafts", {})
    handoff_id = draft_response.json()["handoff"]["handoff_id"]

    invalid = post_json(
        client,
        f"/api/sessions/{session.id}/handoffs/{handoff_id}/confirm",
        {"payload": {"candidates": "not-a-list"}},
        HTTP_IDEMPOTENCY_KEY="invalid-payload-1",
    )
    assert invalid.status_code == 400
    assert SessionRow.objects.using("session").filter(parent_session_id=session.id).count() == 0
    assert OutboxEventRow.objects.using("session").count() == 0


@pytest.mark.django_db(databases=["default", "session"])
def test_formulation_to_material_handoff_accepts_typed_formulation_payload() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member, stage="formulation")
    client = Client()
    login_client(client, member)
    draft = HandoffDraft(
        from_stage="formulation",
        to_stage="material",
        prompt="基于上游候选配方编写实验方案与物料清单。",
        payload={
            "formulation": {
                "components": [
                    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
                ],
                "process_params": {"temperature_c": 45, "water_content_ppm": 12},
            },
            "validation_report": {"passed": True, "rules_checked": 10},
            "evidence_refs": ["P-1"],
        },
        artifact_refs=[],
        suggested_skills=["material_writing"],
    )
    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.draft_handoff.return_value = draft
        draft_response = post_json(client, f"/api/sessions/{session.id}/handoff/drafts", {})
    assert draft_response.status_code == 201, draft_response.content
    handoff = draft_response.json()["handoff"]
    assert handoff["to_stage"] == "material"
    assert handoff["payload"]["formulation"]["components"][0]["ratio"] == 0.3
    assert handoff["payload"]["validation_report"]["passed"] is True

    confirmed = post_json(
        client,
        f"/api/sessions/{session.id}/handoffs/{handoff['handoff_id']}/confirm",
        {},
        HTTP_IDEMPOTENCY_KEY="formulation-material-1",
    )
    assert confirmed.status_code == 200, confirmed.content
    assert confirmed.json()["session"]["stage"] == "material"
    event = OutboxEventRow.objects.using("session").get(
        aggregate_id=UUID(handoff["handoff_id"])
    )
    assert event.payload["payload"]["formulation"]["process_params"]["water_content_ppm"] == 12
