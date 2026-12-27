from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.index.repository import DjangoMemoryIndexReadRepository
from adapter.db.session.models import InboxReceipt, TaskEvent
from adapter.events.task_events import TaskEventProjection
from django.db import connections
from django.test import Client
from sextans.contracts import SSEEvent, SSEEventType
from test_rbac_api import create_session_row, create_tenant, create_user, login_client
from test_research_task_dispatch import make_task


class TestMemoryIndexApi:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_control_plane_exposes_only_latest_index_metadata_with_session_rbac(self) -> None:
        tenant = create_tenant()
        owner = create_user("member", tenant)
        viewer = create_user("viewer", tenant)
        other = create_user("member", tenant)
        outsider = create_user("member")
        session = create_session_row(owner)
        reference = {
            "record_id": str(uuid4()),
            "kind": "domain.validation.completed",
            "sequence": 1,
            "sha256": "a" * 64,
            "role": "member",
        }
        index_id = uuid4()
        with connections["session"].cursor() as cursor:
            for version in (1, 2):
                cursor.execute(
                    """INSERT INTO mcp_memory.memory_index_revision (
                        index_id,tenant_id,session_id,version,idempotency_key,reason,summary,tags,
                        record_refs,content_sha256,user_id,actor_id,actor_kind,actor_role,created_at)
                    VALUES (%s,%s,%s,%s,%s,'关键核验',%s,%s::jsonb,%s::jsonb,%s,%s,
                        'main','main_assistant','member',%s)""",
                    [
                        index_id,
                        tenant.id,
                        session.id,
                        version,
                        f"api-index-{version}",
                        f"主助手摘要第 {version} 版",
                        json.dumps(["核验"]),
                        json.dumps([reference]),
                        "b" * 64,
                        owner.id,
                        datetime.now(UTC),
                    ],
                )
        client = Client()
        for user in (owner, viewer):
            login_client(client, user)
            response = client.get(f"/api/sessions/{session.id}/memory-indexes")
            assert response.status_code == 200
            assert response.json()["indexes"] == [
                {
                    "user_id": str(owner.id),
                    "actor_id": "main",
                    "actor_kind": "main_assistant",
                    "actor_role": "member",
                    "content_sha256": "b" * 64,
                    "created_at": response.json()["indexes"][0]["created_at"],
                    "idempotency_key": "api-index-2",
                    "index_id": str(index_id),
                    "provenance": "agent_summary",
                    "reason": "关键核验",
                    "record_refs": [reference],
                    "schema_version": "1",
                    "session_id": str(session.id),
                    "summary": "主助手摘要第 2 版",
                    "tags": ["核验"],
                    "tenant_id": str(tenant.id),
                    "version": 2,
                }
            ]
            assert "payload" not in response.text
        login_client(client, other)
        assert client.get(f"/api/sessions/{session.id}/memory-indexes").status_code == 403
        login_client(client, outsider)
        assert client.get(f"/api/sessions/{session.id}/memory-indexes").status_code == 404
        assert DjangoMemoryIndexReadRepository().list(tenant.id, session.id)[0].version == 2

    @pytest.mark.django_db(databases=["default", "session"])
    def test_index_sse_projection_reuses_inbox_idempotency(self) -> None:
        task_id, user = make_task()
        event = SSEEvent(
            id="memory-index-event-1",
            type=SSEEventType.MEMORY_INDEX_CREATED,
            session_id=str(task_id),
            created_at=datetime.now(UTC),
            data={
                "event_id": "memory-index-event-1", "run_id": "run-index",
                "tenant_id": str(user.tenant_id), "version": 1,
                "index_id": str(uuid4()), "content_sha256": "a" * 64,
                "provenance": "agent_summary",
            },
        )
        TaskEventProjection().handle(event)
        TaskEventProjection().handle(event)
        receipt = InboxReceipt.objects.using("session").get(event_id=event.id)
        assert receipt.status == "processed"
        assert receipt.processed_at is not None
        stored = TaskEvent.objects.using("session").get(event_id=event.id)
        assert stored.event_type == "memory.index.created"
        assert stored.payload["provenance"] == "agent_summary"
