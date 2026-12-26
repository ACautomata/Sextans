from __future__ import annotations

from uuid import uuid4

import pytest
from memory.application.hotnote.model import ActorIdentity, TaskAccess
from memory.application.index.access import MemoryAuthorization
from memory.application.index.model import MemoryIndexConflict, MemoryIndexForbidden
from memory.application.index.use_case import MemoryIndexUseCase
from memory_fakes import InMemoryIndexRepository, InMemoryRawReferences, InMemoryTaskAccess
from sextans.contracts.memory import MemoryIndexCreateInput


class TestMemoryIndex:
    @pytest.fixture
    def index_setup(self):
        tenant_id, owner_id, session_id = uuid4(), uuid4(), uuid4()
        records = InMemoryRawReferences(tenant_id, session_id, owner_id)
        first = records.add(kind="tool_call.completed", payload={"result": "complete"})
        second = records.add(kind="message.completed", payload={"text": "persistent message"})
        repository = InMemoryIndexRepository()
        use_case = MemoryIndexUseCase(
            repository, InMemoryTaskAccess(tenant_id, session_id, owner_id), records
        )
        return (
            use_case,
            ActorIdentity(tenant_id, owner_id, session_id, "member"),
            session_id,
            first,
            second,
        )

    async def test_agent_creates_one_idempotent_composite_index_of_persisted_records(
        self,
        index_setup,
    ) -> None:
        use_case, identity, session_id, first, second = index_setup
        request = MemoryIndexCreateInput(
            session_id=session_id,
            idempotency_key="remember-low-temperature-result",
            reason="低温结果决定后续配方约束",
            summary="已完成工具调用与主助手结论",
            tags=["electrolyte", "low-temperature"],
            record_refs=[first.id, second.id],
        )
        created = await use_case.create(identity, request)
        repeated = await use_case.create(identity, request)

        assert created.index.reason == "低温结果决定后续配方约束"
        assert created.index.summary == "已完成工具调用与主助手结论"
        assert [ref.record_id for ref in created.index.record_refs] == [first.id, second.id]
        assert [ref.sequence for ref in created.index.record_refs] == [1, 2]
        assert created.index.version == 1
        assert created.events[0].type == "memory.index.created"
        assert repeated.index.index_id == created.index.index_id
        assert repeated.index.content_sha256 == created.index.content_sha256
        assert repeated.events == []
        assert first.sha256 not in created.index.summary
        assert created.index.model_dump()["record_refs"][0].keys() == {
            "record_id",
            "kind",
            "sequence",
            "sha256",
            "role",
        }
        assert "persistent message" not in created.index.model_dump_json()

    async def test_tool_call_index_requires_completed_persistent_raw_record(
        self, index_setup
    ) -> None:
        use_case, identity, session_id, first, _ = index_setup
        use_case._records.mark_incomplete(first.id)
        request = MemoryIndexCreateInput(
            session_id=session_id,
            idempotency_key="unfinished-tool",
            reason="未完成结果不得被当成事实",
            summary="待完成工具",
            record_refs=[first.id],
        )
        with pytest.raises(MemoryIndexConflict):
            await use_case.create(identity, request)
        assert (
            await use_case._repository.by_idempotency_key(
                identity.tenant_id, session_id, request.idempotency_key
            )
            is None
        )

    async def test_signed_teammate_grant_is_least_privilege_and_never_impersonates_main(
        self,
        index_setup,
    ) -> None:
        _, identity, session_id, _, _ = index_setup
        task = TaskAccess(
            tenant_id=identity.tenant_id,
            session_id=session_id,
            owner_id=identity.user_id,
            can_read=True,
            can_write=False,
            writable=True,
        )
        teammate_id = uuid4()
        teammate = ActorIdentity(
            identity.tenant_id,
            identity.user_id,
            session_id,
            "member",
            actor_kind="teammate",
            actor_id=f"teammate:{teammate_id}",
            allowed_tools=frozenset({"memory_index_query", "memory_raw_record_read"}),
            teammate_id=teammate_id,
        )
        authorization = MemoryAuthorization()
        assert authorization.read_scope(teammate, task) == teammate
        with pytest.raises(MemoryIndexForbidden):
            authorization.require(teammate, task, write=True)
        with pytest.raises(MemoryIndexForbidden):
            authorization.read_scope(
                ActorIdentity(identity.tenant_id, identity.user_id, session_id, "viewer"), task
            )
        with pytest.raises(MemoryIndexForbidden):
            authorization.read_scope(
                ActorIdentity(identity.tenant_id, uuid4(), session_id, "member"), task
            )
