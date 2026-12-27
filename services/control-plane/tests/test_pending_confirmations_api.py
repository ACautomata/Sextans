from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.session.models import ReviewConfirmation, Teammate
from django.test import Client
from test_rbac_api import create_session_row, create_tenant, create_user, login_client


class TestPendingConfirmationsApi:
    @pytest.mark.django_db(databases=["default", "session"])
    def test_pending_confirmation_recovery_endpoint_restores_gate_after_stream_loss(self) -> None:
        tenant = create_tenant()
        owner = create_user("member", tenant)
        viewer = create_user("viewer", tenant)
        other = create_user("member", tenant)
        outsider = create_user("member")
        session = create_session_row(owner)
        Teammate.objects.using("session").create(
            tenant_id=tenant.id,
            task_id=session.id,
            user_id=owner.id,
            actor_id="teammate:worker-1",
            run_id="run-worker",
            status="waiting",
            idempotency_key="worker-1",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        gate = ReviewConfirmation.objects.using("session").create(
            id=uuid4(),
            tenant_id=tenant.id,
            session_id=session.id,
            interrupt_id="gate-recovered",
            actor_kind="teammate",
            actor_id="teammate:worker-1",
            run_id="run-worker",
            user_id=owner.id,
            reviews=[
                {
                    "tool_call_id": "call-recovered",
                    "tool_name": "compute_properties",
                    "mcp_server": "properties",
                    "input": {"smiles": ["CCO"]},
                    "reason": "需要人工确认",
                }
            ],
            version=2,
            status="pending",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        ReviewConfirmation.objects.using("session").create(
            id=uuid4(),
            tenant_id=tenant.id,
            session_id=session.id,
            interrupt_id="gate-resolved",
            actor_kind="main_assistant",
            actor_id="main",
            run_id="run-main",
            user_id=owner.id,
            reviews=[],
            status="resolved",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )

        client = Client()
        for user in (owner, viewer):
            login_client(client, user)
            response = client.get(f"/api/sessions/{session.id}/confirmations")
            assert response.status_code == 200, response.content
            confirmations = response.json()["confirmations"]
            assert [item["interrupt_id"] for item in confirmations] == [gate.interrupt_id]
            assert confirmations[0] == {
                "confirmation_id": str(gate.id),
                "interrupt_id": "gate-recovered",
                "run_id": "run-worker",
                "actor_kind": "teammate",
                "actor_id": "teammate:worker-1",
                "version": 2,
                "reviews": [
                    {
                        "tool_call_id": "call-recovered",
                        "tool_name": "compute_properties",
                        "mcp_server": "properties",
                        "input": {"smiles": ["CCO"]},
                        "reason": "需要人工确认",
                    }
                ],
            }

        login_client(client, other)
        assert client.get(f"/api/sessions/{session.id}/confirmations").status_code == 403
        login_client(client, outsider)
        assert client.get(f"/api/sessions/{session.id}/confirmations").status_code == 404
