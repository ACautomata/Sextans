from __future__ import annotations

import asyncio
import logging
from typing import Any
from uuid import UUID, uuid4

import pytest
from runtime_app.config import Settings
from runtime_app.main import RuntimeApplication
from runtime_app.runs import InflightRun, RedisInflightRunStore, RunBusy, RunRegistry
from sextans_contracts import ErrorCode


class FakeRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.keys: dict[str, str] = {}
        self.closed = False

    async def hset(self, key: str, field: str, value: str) -> int:
        self.hashes.setdefault(key, {})[field] = value
        return 1

    async def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    async def hdel(self, key: str, field: str) -> int:
        return 1 if self.hashes.get(key, {}).pop(field, None) is not None else 0

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def exists(self, key: str) -> int:
        return 1 if key in self.keys else 0

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.keys[key] = value
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.keys.pop(key, None) is not None else 0

    async def aclose(self) -> None:
        self.closed = True


class FakeInflightStore:
    def __init__(self, orphans: list[InflightRun] | None = None) -> None:
        self.orphans = orphans or []
        self.started = False
        self.closed = False
        self.added: list[tuple[str, str, str]] = []
        self.removed: list[tuple[str, str]] = []

    async def start(self) -> None:
        self.started = True

    async def close(self) -> None:
        self.closed = True

    async def add(self, session_id: str, run_id: str, tenant_id: str) -> None:
        self.added.append((session_id, run_id, tenant_id))

    async def remove(self, session_id: str, run_id: str) -> None:
        self.removed.append((session_id, run_id))

    async def claim_orphans(self) -> list[InflightRun]:
        return list(self.orphans)


async def test_redis_inflight_store_claims_only_orphans_of_dead_instances() -> None:
    redis = FakeRedis()
    live = RedisInflightRunStore(
        client=redis, instance_id="instance-live", heartbeat_interval_seconds=60
    )
    dead = RedisInflightRunStore(
        client=redis, instance_id="instance-dead", heartbeat_interval_seconds=60
    )
    await live.start()
    await dead.start()
    await live.add("session-live", "run-live", "tenant-live")
    await dead.add("session-dead", "run-dead", "tenant-dead")
    await redis.delete("sextans:runtime:instance:instance-dead")

    orphans = await live.claim_orphans()

    assert orphans == [
        InflightRun(session_id="session-dead", run_id="run-dead", tenant_id="tenant-dead")
    ]
    assert await redis.hget("sextans:runtime:inflight", "session-live") is not None
    assert await redis.hget("sextans:runtime:inflight", "session-dead") is None
    await live.close()
    await dead.close()


async def test_run_registry_tracks_inflight_runs_in_store() -> None:
    store = FakeInflightStore()
    registry = RunRegistry(inflight=store)
    release = asyncio.Event()

    async def run() -> None:
        await release.wait()

    task = await registry.start("session-1", "run-1", run, tenant_id="tenant-1")
    assert store.added == [("session-1", "run-1", "tenant-1")]

    release.set()
    await task
    assert store.removed == [("session-1", "run-1")]


async def test_runtime_startup_reconciles_orphaned_run_and_emits_error_event(caplog) -> None:
    orphan = InflightRun(
        session_id=str(uuid4()), run_id="run-orphan", tenant_id=str(uuid4())
    )
    store = FakeInflightStore(orphans=[orphan])
    reported: list[tuple[Any, ...]] = []

    class RecordingOrchestrator:
        async def report_failure(
            self,
            session_id: UUID,
            tenant_id: UUID,
            run_id: str,
            code: ErrorCode,
            message: str,
        ) -> None:
            reported.append((session_id, tenant_id, run_id, code, message))

    settings = Settings.from_env(
        {
            "INTERNAL_JWT_SECRET": "injected-secret",
            "ALLOW_DEV_DEFAULTS": "true",
            "LLM_PROVIDER": "scripted",
        }
    )
    runtime = RuntimeApplication(settings=settings)
    runtime._orchestrator = RecordingOrchestrator()
    runtime._runs = RunRegistry(inflight=store)

    with caplog.at_level(logging.WARNING):
        await runtime.reconcile_inflight_runs()

    assert store.started is True
    assert reported == [
        (
            UUID(orphan.session_id),
            UUID(orphan.tenant_id),
            "run-orphan",
            ErrorCode.INTERNAL,
            "服务重启导致运行中断，请重试",
        )
    ]
    assert any("run-orphan" in record.getMessage() for record in caplog.records)


async def test_runtime_periodically_reconciles_orphans_after_startup(caplog) -> None:
    orphan = InflightRun(
        session_id=str(uuid4()), run_id="run-late-orphan", tenant_id=str(uuid4())
    )
    store = FakeInflightStore()
    reported: list[tuple[Any, ...]] = []

    class RecordingOrchestrator:
        async def report_failure(
            self,
            session_id: UUID,
            tenant_id: UUID,
            run_id: str,
            code: ErrorCode,
            message: str,
        ) -> None:
            reported.append((session_id, tenant_id, run_id, code, message))

    settings = Settings.from_env(
        {
            "INTERNAL_JWT_SECRET": "injected-secret",
            "ALLOW_DEV_DEFAULTS": "true",
            "LLM_PROVIDER": "scripted",
            "INFLIGHT_RECONCILE_INTERVAL_SECONDS": "0.01",
        }
    )
    runtime = RuntimeApplication(settings=settings)
    runtime._orchestrator = RecordingOrchestrator()
    runtime._runs = RunRegistry(inflight=store)
    await runtime.reconcile_inflight_runs()
    assert reported == []

    # A peer replica dies after this runtime started: its heartbeat expires later.
    store.orphans.append(orphan)
    task = asyncio.create_task(runtime._reconcile_inflight_loop())
    try:
        for _ in range(200):
            if reported:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert reported == [
        (
            UUID(orphan.session_id),
            UUID(orphan.tenant_id),
            "run-late-orphan",
            ErrorCode.INTERNAL,
            "服务重启导致运行中断，请重试",
        )
    ]
    assert store.started is True


async def test_redis_inflight_store_start_is_idempotent_and_keeps_one_heartbeat() -> None:
    redis = FakeRedis()
    store = RedisInflightRunStore(
        client=redis, instance_id="instance-1", heartbeat_interval_seconds=0.01
    )
    await store.start()
    first_task = store._heartbeat_task
    await store.start()
    assert store._heartbeat_task is first_task
    await store.close()
    assert redis.closed is True


async def test_run_registry_accepts_same_run_id_retry_and_rejects_another_run() -> None:
    registry = RunRegistry()
    release = asyncio.Event()
    starts: list[str] = []

    async def run() -> None:
        starts.append("run-1")
        await release.wait()

    first = await registry.start("session-1", "run-1", run)
    duplicate = await registry.start("session-1", "run-1", run)
    assert duplicate is first
    with pytest.raises(RunBusy):
        await registry.start("session-1", "run-2", run)
    release.set()
    await first
    assert starts == ["run-1"]


async def test_cancel_during_inflight_start_prevents_side_effects_and_cleans_inflight() -> None:
    class BlockingInflightStore(FakeInflightStore):
        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def add(self, session_id: str, run_id: str, tenant_id: str) -> None:
            self.added.append((session_id, run_id, tenant_id))
            self.entered.set()
            await self.release.wait()

    store = BlockingInflightStore()
    registry = RunRegistry(inflight=store)
    ran: list[str] = []

    async def side_effect() -> None:
        ran.append("old")

    starting = asyncio.create_task(
        registry.start("session-1", "run-1", side_effect, tenant_id="tenant-1")
    )
    await asyncio.wait_for(store.entered.wait(), timeout=1)
    assert await registry.cancel("session-1", "run-1") is False
    store.release.set()
    assert await asyncio.wait_for(starting, timeout=1) is None
    await asyncio.sleep(0)
    assert ran == []
    assert store.removed == [("session-1", "run-1")]

    release = asyncio.Event()

    async def next_run() -> None:
        ran.append("next")
        await release.wait()

    task = await registry.start("session-1", "run-2", next_run)
    assert task is not None
    release.set()
    await task
    assert ran == ["next"]


async def test_cancel_before_late_start_blocks_same_run_but_not_new_run() -> None:
    registry = RunRegistry()
    ran: list[str] = []

    async def side_effect() -> None:
        ran.append("old")

    assert await registry.cancel("session-1", "run-1") is False
    assert await registry.start("session-1", "run-1", side_effect) is None
    await asyncio.sleep(0)
    assert ran == []

    release = asyncio.Event()

    async def next_run() -> None:
        ran.append("next")
        await release.wait()

    task = await registry.start("session-1", "run-2", next_run)
    assert task is not None
    release.set()
    await task
    assert ran == ["next"]
