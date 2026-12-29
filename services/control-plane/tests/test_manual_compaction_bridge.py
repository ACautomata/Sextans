from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.runtime.client import HttpAgentRuntimeGateway
from application.session.model import Session
from django.conf import settings
from django.test import Client
from langchain_core.messages import BaseMessage, HumanMessage
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.compaction.manual import ManualCompactionService
from runtime.app.compaction.model import CompactionConfig
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import (
    InMemoryProjectionRepository,
    RecorderArchiveSequenceLookup,
    TrajectoryContentReader,
)
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.main import RuntimeApplication
from starlette.testclient import TestClient


@dataclass(frozen=True)
class BridgeCheckpointSnapshot:
    values: dict[str, Any]


class BridgeCheckpointStore:
    def __init__(self) -> None:
        self.states: dict[str, dict[str, Any]] = {}

    def put(self, thread_id: str, state: dict[str, Any]) -> None:
        self.states[thread_id] = state

    async def checkpoint_for(
        self, session_id: UUID, execution_id: str | None = None
    ) -> BridgeCheckpointSnapshot:
        thread_id = execution_id or str(session_id)
        return BridgeCheckpointSnapshot(values=dict(self.states.get(thread_id, {})))


class BridgePromptSource:
    def schemas_for(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        return []

    async def hot_note_section(self, state: dict[str, Any]) -> str:
        return ""

    def system_block(self, state: dict[str, Any], hot_note_section: str = "") -> str:
        return "系统提示"


class BridgeSessionLookup:
    def __init__(self) -> None:
        self.rows: dict[str, str] = {}

    async def exists(self, session_id: UUID, tenant_id: UUID) -> bool:
        return self.rows.get(str(session_id)) == str(tenant_id)


class BridgeRuntime:
    def __init__(
        self,
        session_id: UUID,
        tenant_id: UUID,
        max_tokens: int = 4000,
    ) -> None:
        self.thread_id = str(session_id)
        self.archive = InMemoryArchiveRecorder()
        capture = ArchiveCapture(self.archive, max_retries=0)
        budget = ContextBudget(max_tokens=max_tokens, tool_output_max_chars=12000)
        config = CompactionConfig(
            trigger_fraction=0.70, tail_fraction=0.20, failure_threshold=3
        )
        self.auto_repo = InMemoryProjectionRepository()
        self.manual_repo = InMemoryProjectionRepository()
        self.auto_compactor = self._make_compactor(
            self.auto_repo, config, budget, capture
        )
        self.manual_compactor = self._make_compactor(
            self.manual_repo, config, budget, capture
        )
        self.checkpoints = BridgeCheckpointStore()
        self.sessions = BridgeSessionLookup()
        self.sessions.rows[str(session_id)] = str(tenant_id)
        self.runtime = RuntimeApplication(
            settings=Settings.from_env(
                {
                    "ALLOW_DEV_DEFAULTS": "true",
                    "INTERNAL_JWT_SECRET": settings.INTERNAL_JWT_SECRET,
                }
            )
        )
        self.runtime._manual_compaction = ManualCompactionService(
            compactor=self.manual_compactor,
            checkpoints=self.checkpoints,
            prompts=BridgePromptSource(),
            sessions=self.sessions,
        )
        self.runtime._orchestrator = self.checkpoints

    def _make_compactor(
        self,
        repository: InMemoryProjectionRepository,
        config: CompactionConfig,
        budget: ContextBudget,
        capture: ArchiveCapture,
    ) -> ContextCompactor:
        return ContextCompactor(
            config=config,
            repository=repository,
            sequence_lookup=RecorderArchiveSequenceLookup(self.archive),
            trajectory=capture,
            context_budget=budget,
                   content_reader=TrajectoryContentReader(capture),
                   algorithm_registry=AlgorithmRegistry.default(budget),
        )

    def gateway(self) -> HttpAgentRuntimeGateway:
        test_client = TestClient(self.runtime.app, base_url="http://runtime")
        return HttpAgentRuntimeGateway(
            base_url="http://runtime",
            secret=settings.INTERNAL_JWT_SECRET,
            client=test_client,
        )


class TestControlPlaneToRuntimeCompactionBridge:
    def create_tenant(self) -> TenantRow:
        return TenantRow.objects.using("default").create(
            name="桥接租户", slug=f"bridge-{uuid4().hex[:8]}"
        )

    def create_user(self, role: str, tenant: TenantRow) -> UserRow:
        return UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"bridge-user-{uuid4().hex[:8]}",
            role=role,
            email=f"{uuid4().hex[:6]}@example.com",
            password_hash="not-a-real-hash",
        )

    def login_client(self, user: UserRow) -> Client:
        client = Client()
        session = client.session
        session["user_id"] = str(user.id)
        session.save()
        return client

    def create_session_row(self, user: UserRow) -> Session:
        session = Session.create(
            tenant_id=user.tenant_id,
            user_id=user.id,
            title="端到端手动压缩会话",
            now=datetime.now(UTC),
        )
        DjangoSessionRepository().add(session)
        return session

    def post_json(self, client: Client, session_id: UUID, payload: dict):
        return client.post(
            f"/api/sessions/{session_id}/compact",
            data=json.dumps(payload),
            content_type="application/json",
        )

    def history(self, count: int, filler_chars: int) -> list[BaseMessage]:
        messages: list[BaseMessage] = [
            HumanMessage(
                content="初始约束：固化温度不得超过 60 度，只用水系溶剂。",
                id="bridge-msg-opening",
            )
        ]
        for index in range(count):
            messages.append(
                HumanMessage(
                    content=f"第{index}轮约束：压力上限 {10 + index} MPa。"
                    + "细" * filler_chars,
                    id=f"bridge-msg-{index}",
                )
            )
        messages.append(
            HumanMessage(content="最新指令：汇总当前结论。", id="bridge-msg-tail")
        )
        return messages

    @pytest.mark.django_db(databases=["default", "session"])
    def test_manual_via_control_plane_matches_auto_projection_and_is_idempotent(self) -> None:
        tenant = self.create_tenant()
        owner = self.create_user("member", tenant)
        session = self.create_session_row(owner)
        bridge = BridgeRuntime(session.id, session.tenant_id)
        state: dict[str, Any] = {
            "messages": self.history(count=12, filler_chars=300),
            "session_id": str(session.id),
            "tenant_id": str(session.tenant_id),
            "user_id": str(owner.id),
            "run_id": "run-manual-bridge",
            "request_id": "req-manual-bridge",
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        bridge.checkpoints.put(bridge.thread_id, state)

        auto_view = asyncio.run(
            bridge.auto_compactor.view_for(
                dict(state),
                "系统提示",
                [],
                thread_id=bridge.thread_id,
                trigger_source="auto",
            )
        )
        assert auto_view is not None and auto_view.compacted_now is True

        def compacted_records() -> list[Any]:
            records = asyncio.run(bridge.archive.list_records(session.id))
            return [r for r in records if r.kind == "context.compacted"]

        count_after_auto = len(compacted_records())
        assert count_after_auto == 1

        client = self.login_client(owner)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            gateway.return_value = bridge.gateway()
            first = self.post_json(
                client, session.id, {"focus": "保留压力约束"}
            )
            assert first.status_code == 200, first.content
            body = first.json()
            assert body["compacted"] is True
            assert body["trigger_source"] == "manual"
            assert body["focus"] == "保留压力约束"
            assert body["content_hash"] == auto_view.projection.content_hash
            assert body["from_seq"] == auto_view.projection.from_seq
            assert body["to_seq"] == auto_view.projection.to_seq
            assert body["projection_id"] == str(auto_view.projection.projection_id)

            active = asyncio.run(bridge.manual_repo.get_active(bridge.thread_id))
            assert active is not None
            assert active.trigger_source == "manual"
            assert active.audit_metadata["focus"] == "保留压力约束"
            assert active.content_text == auto_view.projection.content_text

            manual_slots = asyncio.run(
                bridge.manual_repo.slots_for(active.projection_id)
            )
            auto_slots = asyncio.run(
                bridge.auto_repo.slots_for(auto_view.projection.projection_id)
            )
            assert {s.slot_key: s.body for s in manual_slots} == {
                s.slot_key: s.body for s in auto_slots
            }

            assert len(compacted_records()) == count_after_auto + 1
            latest = compacted_records()[-1]
            assert latest.payload["trigger_source"] == "manual"
            assert latest.payload["focus"] == "保留压力约束"
            stored_messages = bridge.checkpoints.states[bridge.thread_id]["messages"]
            assert [(m.id, m.content) for m in stored_messages] == [
                (m.id, m.content) for m in state["messages"]
            ]

            second = self.post_json(
                client, session.id, {"focus": "保留压力约束"}
            )
            assert second.status_code == 200, second.content
            repeat = second.json()
            assert repeat["compacted"] is False
            assert repeat["projection_id"] == body["projection_id"]
            assert repeat["content_hash"] == body["content_hash"]
            assert len(compacted_records()) == count_after_auto + 1
            assert len(
                asyncio.run(bridge.manual_repo.list_projections(bridge.thread_id))
            ) == 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_non_owner_rejected_by_control_plane_without_reaching_real_runtime(self) -> None:
        tenant = self.create_tenant()
        owner = self.create_user("member", tenant)
        peer = self.create_user("member", tenant)
        session = self.create_session_row(owner)
        bridge = BridgeRuntime(session.id, session.tenant_id)
        bridge.checkpoints.put(
            bridge.thread_id,
            {
                "messages": self.history(count=12, filler_chars=300),
                "session_id": str(session.id),
                "tenant_id": str(session.tenant_id),
                "user_id": str(owner.id),
                "run_id": "run-manual-bridge-peer",
                "request_id": "req-manual-bridge-peer",
                "actor_kind": "main_assistant",
                "actor_id": "main",
            },
        )
        client = self.login_client(peer)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            gateway.return_value = bridge.gateway()
            denied = self.post_json(client, session.id, {})
            assert denied.status_code == 403
        assert asyncio.run(bridge.manual_repo.get_active(bridge.thread_id)) is None
        assert asyncio.run(bridge.manual_repo.list_projections(bridge.thread_id)) == []
