from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import HandoffDocument as HandoffDocumentRow
from application.session.model import Session
from django.contrib.auth.hashers import make_password
from django.test import Client
from sextans.contracts import HandoffDraft, HandoffDraftContextReport
from testsupport.historical_stage_fixture import HistoricalStageFixture


class TestHandoffContextReportPersistence:
    def create_tenant(self) -> TenantRow:
        return TenantRow.objects.using("default").create(
            name="演示租户", slug=f"demo-{uuid4().hex[:8]}"
        )

    def create_user(self, role: str, tenant: TenantRow) -> UserRow:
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

    def create_session_row(self, user: UserRow) -> Session:
        now = datetime.now(UTC)
        session = Session(
            id=uuid4(),
            tenant_id=user.tenant_id,
            user_id=user.id,
            stage="molecule",
            title="高镍三元电解液添加剂筛查",
            status="active",
            depth=0,
            created_at=now,
            updated_at=now,
        )
        DjangoSessionRepository().add(session)
        return session

    @pytest.mark.django_db(databases=["default", "session"])
    def test_handoff_api_exposes_context_report_provenance(self) -> None:
        member = self.create_user("member", self.create_tenant())
        session = self.create_session_row(member)
        report = HandoffDraftContextReport(
            total_messages=42,
            included_messages=20,
            summarized_messages=18,
            dropped_messages=4,
            truncated_messages=2,
            max_tokens=24000,
        )
        draft = HandoffDraft(
            from_stage="molecule",
            to_stage="formulation",
            instruction="优先考虑成膜性能",
            prompt="基于上游候选分子筛选满足高镍三元电解液要求的配方。",
            payload={"candidates": [], "criteria": {}, "evidence_refs": []},
            suggested_skills=["formulation_screening"],
            context_report=report,
        )
        document, _ = HistoricalStageFixture(session).handoff(session, draft)
        client = Client()
        self.login_client(client, member)

        listed = client.get(f"/api/sessions/{session.id}/handoffs")
        assert listed.status_code == 200
        handoff = listed.json()["handoffs"][0]
        assert handoff["context_report"] == report.model_dump(mode="json")
        row = HandoffDocumentRow.objects.using("session").get(id=document.id)
        assert row.context_report == report.model_dump(mode="json")
