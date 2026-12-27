from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Protocol

import redis.asyncio as aioredis
from sextans.common import Uuid7

logger = logging.getLogger(__name__)


class RunBusy(Exception):
    """A research task already has one active main run."""


class RunCapacityExceeded(Exception):
    """Raised when a new run would exceed the configured concurrency limit."""


@dataclass(frozen=True)
class InflightRun:
    """A run recorded in the shared store so a restarted runtime can reconcile it."""

    session_id: str
    run_id: str
    tenant_id: str


class InflightRunStore(Protocol):
    async def start(self) -> None: ...

    async def close(self) -> None: ...

    async def add(self, session_id: str, run_id: str, tenant_id: str) -> None: ...

    async def remove(self, session_id: str, run_id: str) -> None: ...

    async def claim_orphans(self) -> list[InflightRun]: ...


class RedisInflightRunStore:
    """Records in-flight runs in Redis and detects runs orphaned by a dead runtime instance."""

    INFLIGHT_KEY = "sextans:runtime:inflight"
    INSTANCE_KEY_PREFIX = "sextans:runtime:instance:"

    def __init__(
        self,
        redis_url: str | None = None,
        client: Any | None = None,
        instance_id: str | None = None,
        heartbeat_ttl_seconds: int = 30,
        heartbeat_interval_seconds: float = 10.0,
    ) -> None:
        self._redis_url = redis_url
        self._client = client
        self._instance_id = instance_id or str(Uuid7.new())
        self._heartbeat_ttl_seconds = heartbeat_ttl_seconds
        self._heartbeat_interval_seconds = heartbeat_interval_seconds
        self._heartbeat_task: asyncio.Task[None] | None = None

    def _redis(self) -> Any:
        if self._client is None:
            self._client = aioredis.from_url(
                self._redis_url or "redis://localhost:6379/0", decode_responses=True
            )
        return self._client

    def _heartbeat_key(self, instance_id: str | None = None) -> str:
        return f"{self.INSTANCE_KEY_PREFIX}{instance_id or self._instance_id}"

    async def start(self) -> None:
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return
        await self._redis().set(self._heartbeat_key(), "1", ex=self._heartbeat_ttl_seconds)
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_interval_seconds)
            try:
                await self._redis().set(self._heartbeat_key(), "1", ex=self._heartbeat_ttl_seconds)
            except Exception:
                logger.warning("runtime heartbeat failed", exc_info=True)

    async def close(self) -> None:
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            await asyncio.gather(self._heartbeat_task, return_exceptions=True)
            self._heartbeat_task = None
        if self._client is not None:
            try:
                await self._client.delete(self._heartbeat_key())
            except Exception:
                logger.warning("failed to remove runtime heartbeat", exc_info=True)
            await self._client.aclose()
            self._client = None

    async def add(self, session_id: str, run_id: str, tenant_id: str) -> None:
        payload = json.dumps(
            {
                "run_id": run_id,
                "tenant_id": tenant_id,
                "instance_id": self._instance_id,
            }
        )
        await self._redis().hset(self.INFLIGHT_KEY, session_id, payload)

    async def remove(self, session_id: str, run_id: str) -> None:
        client = self._redis()
        raw = await client.hget(self.INFLIGHT_KEY, session_id)
        if raw is None:
            return
        try:
            entry = json.loads(raw)
        except ValueError:
            entry = {}
        if entry.get("run_id") == run_id:
            await client.hdel(self.INFLIGHT_KEY, session_id)

    async def claim_orphans(self) -> list[InflightRun]:
        client = self._redis()
        entries = await client.hgetall(self.INFLIGHT_KEY)
        orphans: list[InflightRun] = []
        for session_id, raw in entries.items():
            try:
                entry = json.loads(raw)
            except ValueError:
                await client.hdel(self.INFLIGHT_KEY, session_id)
                continue
            instance_id = entry.get("instance_id", "")
            if instance_id and await client.exists(self._heartbeat_key(instance_id)):
                continue
            await client.hdel(self.INFLIGHT_KEY, session_id)
            orphans.append(
                InflightRun(
                    session_id=session_id,
                    run_id=entry.get("run_id", ""),
                    tenant_id=entry.get("tenant_id", ""),
                )
            )
        return orphans


class RunRegistry:
    """Tracks in-flight run tasks per session so an active run can be cancelled."""

    def __init__(
        self,
        max_concurrent_runs: int = 8,
        inflight: InflightRunStore | None = None,
        retain_cancellations: bool = False,
    ) -> None:
        self.tasks: set[asyncio.Task[None]] = set()
        self._active: dict[str, tuple[str, asyncio.Task[None]]] = {}
        self._max_concurrent_runs = max_concurrent_runs
        self._inflight = inflight
        self._reserved: int = 0
        self._starting: dict[str, str] = {}
        self._cancelled: set[str] = set()
        self._cancelled_runs: set[str] = set()
        self._retain_cancellations = retain_cancellations

    def active_count(self) -> int:
        return self._reserved + sum(1 for _run_id, task in self._active.values() if not task.done())

    def ensure_capacity(self) -> None:
        if self.active_count() >= self._max_concurrent_runs:
            raise RunCapacityExceeded(f"concurrency limit {self._max_concurrent_runs} reached")

    async def start(
        self,
        session_id: str,
        run_id: str,
        coro_factory: Callable[[], Coroutine[Any, Any, None]],
        tenant_id: str = "",
        *,
        before_start: Callable[[], Awaitable[None]] | None = None,
    ) -> asyncio.Task[None] | None:
        if session_id in self._cancelled:
            return None
        if run_id in self._cancelled_runs:
            return None
        active = self._active.get(session_id)
        if before_start is None and active and not active[1].done() and active[0] == run_id:
            # At-least-once delivery may retry the same durable run identity after
            # a transport response is lost. Returning the existing task is
            # idempotent; a different run id still hits RunBusy below.
            return active[1]
        self.ensure_capacity()
        self._reserved += 1
        try:
            if self._starting.get(session_id) is not None:
                raise RunBusy(f"session {session_id} already has an active run")
            if self.active_run_id(session_id) is not None:
                raise RunBusy(f"session {session_id} already has an active run")
            self._starting[session_id] = run_id
            try:
                await self._record_inflight(session_id, run_id, tenant_id)
                if self._starting.get(session_id) != run_id:
                    return None
                if run_id in self._cancelled_runs or session_id in self._cancelled:
                    await self._remove_inflight(session_id, run_id)
                    return None
                if before_start is not None:
                    try:
                        await before_start()
                    except (Exception, asyncio.CancelledError):
                        await self._remove_inflight(session_id, run_id)
                        raise
                    if run_id in self._cancelled_runs or session_id in self._cancelled:
                        await self._remove_inflight(session_id, run_id)
                        return None
                task = asyncio.create_task(self._tracked(session_id, run_id, coro_factory))
                self.tasks.add(task)
                self._active[session_id] = (run_id, task)
                task.add_done_callback(lambda finished: self._forget(session_id, run_id, finished))
                return task
            finally:
                if self._starting.get(session_id) == run_id:
                    self._starting.pop(session_id, None)
        finally:
            self._reserved -= 1

    async def _record_inflight(self, session_id: str, run_id: str, tenant_id: str) -> None:
        inflight = self._inflight
        if inflight is None:
            return
        try:
            await inflight.add(session_id, run_id, tenant_id)
        except Exception:
            logger.warning("failed to record inflight run %s", run_id, exc_info=True)

    async def _remove_inflight(self, session_id: str, run_id: str) -> None:
        inflight = self._inflight
        if inflight is None:
            return
        try:
            await inflight.remove(session_id, run_id)
        except Exception:
            logger.warning("failed to clear inflight run %s", run_id, exc_info=True)

    async def _tracked(
        self,
        session_id: str,
        run_id: str,
        coro_factory: Callable[[], Coroutine[Any, Any, None]],
    ) -> None:
        try:
            await coro_factory()
        finally:
            await self._remove_inflight(session_id, run_id)

    def _forget(self, session_id: str, run_id: str, task: asyncio.Task[None]) -> None:
        self.tasks.discard(task)
        active = self._active.get(session_id)
        if active is not None and active[0] == run_id:
            self._active.pop(session_id, None)

    def is_cancelled(self, session_id: str) -> bool:
        return session_id in self._cancelled

    def active_run_id(self, session_id: str) -> str | None:
        active = self._active.get(session_id)
        if active is None or active[1].done():
            return None
        return active[0]

    def _remember_cancelled_run(self, run_id: str) -> None:
        self._cancelled_runs.add(run_id)
        while len(self._cancelled_runs) > 1024:
            self._cancelled_runs.pop()

    async def cancel(self, session_id: str, run_id: str | None = None) -> bool:
        active = self._active.get(session_id)
        if active is not None and not active[1].done():
            active_run_id, task = active
            if run_id is not None and active_run_id != run_id:
                return False
            self._remember_cancelled_run(active_run_id)
            if self._retain_cancellations:
                self._cancelled.add(session_id)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return True
        starting = self._starting.get(session_id)
        if starting is not None:
            if run_id is not None and starting != run_id:
                return False
            self._remember_cancelled_run(starting)
            if self._retain_cancellations:
                self._cancelled.add(session_id)
                return True
            # No run task existed yet: report that nothing was cancelled, while
            # the remembered run id still blocks the late claim from starting.
            return False
        if run_id is not None:
            # Remember a cancellation that arrives before a preallocated run's
            # start request reaches this runtime, so the late claim cannot run.
            self._remember_cancelled_run(run_id)
        if self._retain_cancellations:
            self._cancelled.add(session_id)
            return True
        return False

    async def startup(self) -> list[InflightRun]:
        if self._inflight is None:
            return []
        await self._inflight.start()
        return await self._inflight.claim_orphans()

    async def aclose(self) -> None:
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._inflight is not None:
            await self._inflight.close()
