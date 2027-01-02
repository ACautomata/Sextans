from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from runtime.app.config import Settings
from runtime.app.main import RuntimeApplication
from runtime.app.memory.migrations import PostgresMemoryMigrator
from sextans.common import InternalToken
from test_runtime_memory_tools import MemoryHarness, MemoryTestRuntime

_SECRET = "memory-cards-http-secret-0123456789abcdef"


class MemoryCardsHttpFixtures:
    @pytest.fixture
    async def runtime(self) -> AsyncIterator[MemoryTestRuntime]:
        settings = Settings.from_env()
        base = settings.database_url.replace(
            "/sextans", "/" + os.environ["POSTGRES_TEST_DB"]
        )
        test_settings = replace(settings, database_url=base)
        pool = AsyncConnectionPool(
            test_settings.conninfo("runtime_checkpoint"),
            open=False,
            kwargs={
                "autocommit": True,
                "prepare_threshold": 0,
                "row_factory": dict_row,
            },
        )
        archive_pool = AsyncConnectionPool(
            test_settings.conninfo("session"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await pool.open()
        await archive_pool.open()
        try:
            await PostgresMemoryMigrator(pool).migrate()
            yield MemoryTestRuntime(pool, archive_pool)
        finally:
            await pool.close()
            await archive_pool.close()


_HTTP_FIXTURES = MemoryCardsHttpFixtures()
memory_runtime = _HTTP_FIXTURES.runtime


class MemoryCardsHttpScenario:
    def __init__(self, runtime: MemoryTestRuntime) -> None:
        self._runtime = runtime
        self._memory = runtime.memory()
        self._harness = MemoryHarness(self._memory)
        self._application = RuntimeApplication(
            settings=Settings.from_env(
                {
                    "INTERNAL_JWT_SECRET": _SECRET,
                    "ALLOW_DEV_DEFAULTS": "true",
                    "LLM_PROVIDER": "scripted",
                }
            )
        )
        self._application.memory_panel = self._memory.panel

    def url(self, session_id: UUID | str) -> str:
        return f"/internal/sessions/{session_id}/memory-cards"

    def token(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        session_id: UUID | str | None,
        scope: str = "runtime:memory_cards",
    ) -> str:
        return InternalToken.issue(
            secret=_SECRET,
            tenant_id=str(tenant_id),
            user_id=str(user_id),
            request_id=f"req-{uuid4()}",
            scope=scope,
            session_id=None if session_id is None else str(session_id),
        )

    def clear_memory_panel(self) -> None:
        self._application.memory_panel = None

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self._application.app),
            base_url="http://runtime",
        )

    async def write(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        session_id: UUID,
        record_id: UUID,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        context = self._runtime.context(tenant_id, user_id, session_id)
        return await self._harness.write(context, {"refs": [str(record_id)], **args})

    async def forget(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        session_id: UUID,
        key: str,
    ) -> dict[str, Any]:
        context = self._runtime.context(tenant_id, user_id, session_id)
        return await self._harness.forget(context, {"key": key})


class TestMemoryCardsHttpEndpoint:
    async def test_lists_active_cards_pinned_first_with_contract_fields(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        scenario = MemoryCardsHttpScenario(memory_runtime)
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        record_id = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="原始依据",
        )
        await scenario.write(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            record_id=record_id,
            args={
                "key": "note/unpinned",
                "kind": "note",
                "value": "未置顶卡片",
                "tags": ["记录"],
            },
        )
        pinned = await scenario.write(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            record_id=record_id,
            args={
                "key": "goal/main",
                "kind": "goal",
                "value": "置顶目标",
                "refs": [str(record_id)],
                "pinned": True,
            },
        )
        await scenario.write(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            record_id=record_id,
            args={
                "key": "note/superseded",
                "kind": "note",
                "value": "第一版",
                "refs": [str(record_id)],
            },
        )
        await scenario.write(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            record_id=record_id,
            args={
                "key": "note/superseded",
                "kind": "note",
                "value": "第二版",
                "refs": [str(record_id)],
            },
        )
        await scenario.write(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            record_id=record_id,
            args={
                "key": "note/forgotten",
                "kind": "note",
                "value": "将被遗忘",
                "refs": [str(record_id)],
            },
        )
        await scenario.forget(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            key="note/forgotten",
        )

        token = scenario.token(tenant_id=tenant_id, user_id=user_id, session_id=session_id)
        async with scenario.client() as client:
            response = await client.get(
                scenario.url(session_id),
                headers={"Authorization": f"Bearer {token}"},
            )

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["session_id"] == str(session_id)
        assert body["schema_version"]
        cards = body["cards"]
        assert [card["key"] for card in cards] == [
            "goal/main",
            "note/superseded",
            "note/unpinned",
        ]
        assert [card["pinned"] for card in cards] == [True, False, False]
        goal = cards[0]
        assert goal["card_id"] == pinned["card"]["card_id"]
        assert goal["kind"] == "goal"
        assert goal["version"] == 1
        assert goal["value"] == "置顶目标"
        assert goal["refs"] == [str(record_id)]
        assert goal["tags"] == []
        assert goal["state"] == "active"
        assert goal["tenant_id"] == str(tenant_id)
        assert goal["session_id"] == str(session_id)
        assert goal["actor_kind"] == "main_assistant"
        assert goal["actor_id"] == "main"
        assert goal["author_user_id"] == str(user_id)
        assert goal["provenance"] == "agent_summary"
        assert len(goal["content_sha256"]) == 64
        assert goal["created_at"]
        superseded = cards[1]
        assert superseded["version"] == 2
        assert superseded["value"] == "第二版"
        unpinned = cards[2]
        assert unpinned["tags"] == ["记录"]

    async def test_requires_memory_cards_scope_token(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        scenario = MemoryCardsHttpScenario(memory_runtime)
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        valid = scenario.token(tenant_id=tenant_id, user_id=user_id, session_id=session_id)
        wrong_scope = scenario.token(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            scope="runtime:run",
        )
        async with scenario.client() as client:
            unauth = await client.get(scenario.url(session_id))
            wrong = await client.get(
                scenario.url(session_id),
                headers={"Authorization": f"Bearer {wrong_scope}"},
            )
            tampered = await client.get(
                scenario.url(session_id),
                headers={"Authorization": f"Bearer {valid}tampered"},
            )
        assert unauth.status_code == 401
        assert wrong.status_code == 401
        assert tampered.status_code == 401

    async def test_rejects_token_for_another_session(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        scenario = MemoryCardsHttpScenario(memory_runtime)
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        token = scenario.token(
            tenant_id=tenant_id, user_id=user_id, session_id=uuid4()
        )
        missing_session = scenario.token(
            tenant_id=tenant_id, user_id=user_id, session_id=None
        )
        async with scenario.client() as client:
            mismatched = await client.get(
                scenario.url(session_id),
                headers={"Authorization": f"Bearer {token}"},
            )
            unbound = await client.get(
                scenario.url(session_id),
                headers={"Authorization": f"Bearer {missing_session}"},
            )
        assert mismatched.status_code == 403
        assert unbound.status_code == 403

    async def test_isolates_cards_across_tenants(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        scenario = MemoryCardsHttpScenario(memory_runtime)
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        other_tenant_id = uuid4()
        record_id = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="租户 A 的记录",
        )
        await scenario.write(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            record_id=record_id,
            args={
                "key": "note/private",
                "kind": "note",
                "value": "租户 A 的卡片",
                "refs": [str(record_id)],
            },
        )
        foreign_token = scenario.token(
            tenant_id=other_tenant_id, user_id=user_id, session_id=session_id
        )
        owner_token = scenario.token(
            tenant_id=tenant_id, user_id=user_id, session_id=session_id
        )
        async with scenario.client() as client:
            foreign = await client.get(
                scenario.url(session_id),
                headers={"Authorization": f"Bearer {foreign_token}"},
            )
            owner = await client.get(
                scenario.url(session_id),
                headers={"Authorization": f"Bearer {owner_token}"},
            )
        assert foreign.status_code == 200
        assert foreign.json()["cards"] == []
        assert [card["key"] for card in owner.json()["cards"]] == ["note/private"]

    async def test_rejects_token_from_another_user_of_the_same_tenant(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        scenario = MemoryCardsHttpScenario(memory_runtime)
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        record_id = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="任务所属用户的记录",
        )
        await scenario.write(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            record_id=record_id,
            args={
                "key": "note/owner-only",
                "kind": "note",
                "value": "只属于任务所属用户的卡片",
                "refs": [str(record_id)],
            },
        )
        other_user_token = scenario.token(
            tenant_id=tenant_id, user_id=uuid4(), session_id=session_id
        )
        owner_token = scenario.token(
            tenant_id=tenant_id, user_id=user_id, session_id=session_id
        )
        async with scenario.client() as client:
            foreign_user = await client.get(
                scenario.url(session_id),
                headers={"Authorization": f"Bearer {other_user_token}"},
            )
            owner = await client.get(
                scenario.url(session_id),
                headers={"Authorization": f"Bearer {owner_token}"},
            )
        assert foreign_user.status_code == 403
        assert foreign_user.json()["detail"]
        assert [card["key"] for card in owner.json()["cards"]] == ["note/owner-only"]

    async def test_returns_400_for_malformed_session_id_and_503_when_unwired(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        scenario = MemoryCardsHttpScenario(memory_runtime)
        tenant_id, user_id = uuid4(), uuid4()
        token = scenario.token(
            tenant_id=tenant_id, user_id=user_id, session_id="not-a-uuid"
        )
        scenario.clear_memory_panel()
        session_id = uuid4()
        unwired_token = scenario.token(
            tenant_id=tenant_id, user_id=user_id, session_id=session_id
        )
        async with scenario.client() as client:
            malformed = await client.get(
                scenario.url("not-a-uuid"),
                headers={"Authorization": f"Bearer {token}"},
            )
            unwired = await client.get(
                scenario.url(session_id),
                headers={"Authorization": f"Bearer {unwired_token}"},
            )
        assert malformed.status_code == 400
        assert unwired.status_code == 503
