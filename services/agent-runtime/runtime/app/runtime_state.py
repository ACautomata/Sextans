"""Stateful collaborators that own the runtime's external resources and runtimes."""

from __future__ import annotations

from typing import Any

from psycopg_pool import AsyncConnectionPool
from sextans.llm.provider import LLMProvider

from runtime.app.archive.readiness import ArchiveReadinessProbe
from runtime.app.auth import InternalTokenVerifier
from runtime.app.collaboration import TeammateRunCoordinator
from runtime.app.compaction.manual import ManualCompactionService
from runtime.app.config import Settings
from runtime.app.events import RedisEventWriter
from runtime.app.handoff.consumer import HandoffConsumer
from runtime.app.handoff.draft import HandoffDraftRunner
from runtime.app.operations.delivery import (
    DeterministicOperation,
    DurableOperationDelivery,
    HttpOperationEventPublisher,
)
from runtime.app.operations.repository import OperationStore
from runtime.app.runner import RunOrchestrator
from runtime.app.runs import RedisInflightRunStore, RunRegistry


class InternalCallAuthority:
    """Verifies internal runtime JWTs against the configured scope verifiers."""

    def __init__(self, secret: str, scopes: tuple[str, ...]) -> None:
        self._verifiers = {
            scope: InternalTokenVerifier(secret, scope) for scope in scopes
        }

    def verify(self, scope: str, authorization: str | None) -> dict[str, Any]:
        return self._verifiers[scope](authorization)


class RuntimeInfrastructure:
    """Owns process-level connections and readiness probes."""

    def __init__(self) -> None:
        self.pool: AsyncConnectionPool | None = None
        self.archive_pool: AsyncConnectionPool | None = None
        self.events: RedisEventWriter | None = None
        self.archive_readiness: ArchiveReadinessProbe | None = None

    def install(
        self,
        *,
        pool: AsyncConnectionPool,
        archive_pool: AsyncConnectionPool,
        events: RedisEventWriter,
        archive_readiness: ArchiveReadinessProbe,
    ) -> None:
        self.pool = pool
        self.archive_pool = archive_pool
        self.events = events
        self.archive_readiness = archive_readiness

    async def check_postgres(self) -> bool:
        if self.pool is None:
            raise RuntimeError("pool not initialized")
        async with self.pool.connection() as conn:
            await conn.execute("SELECT 1")
        return True

    async def check_redis(self) -> bool:
        return self.events is not None and await self.events.ping()

    async def check_archive_objects(self) -> bool:
        return self.archive_readiness is not None and await self.archive_readiness.ready()

    async def stream_depth(self, stream_key: str) -> int | None:
        if self.events is None:
            return None
        return await self.events.stream_length(stream_key)

    async def close(self) -> None:
        if self.events is not None:
            await self.events.close()
            self.events = None
        if self.archive_pool is not None:
            await self.archive_pool.close()
            self.archive_pool = None
        if self.pool is not None:
            await self.pool.close()
            self.pool = None
        self.archive_readiness = None


class ModelAccess:
    """Owns the configured LLM provider used by startup and readiness checks."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._provider: LLMProvider | None = None

    def provider(self) -> LLMProvider:
        if self._provider is None:
            self._provider = LLMProvider.from_settings(self._settings.llm)
        return self._provider

    async def validate_startup(self) -> None:
        await self.provider().validate_startup()

    async def check_connectivity(self):
        return await self.provider().check_connectivity()

    async def close(self) -> None:
        provider = self._provider
        self._provider = None
        if provider is not None:
            await provider.aclose()


class ExecutionRuntime:
    """Owns the orchestration collaborators serving runs and handoff drafts."""

    def __init__(self) -> None:
        self.orchestrator: RunOrchestrator | None = None
        self.teammates: TeammateRunCoordinator | None = None
        self.handoff_runner: HandoffDraftRunner | None = None
        self.handoff_consumer: HandoffConsumer | None = None
        self.manual_compaction: ManualCompactionService | None = None

    def install(
        self,
        *,
        orchestrator: RunOrchestrator,
        teammates: TeammateRunCoordinator,
        handoff_runner: HandoffDraftRunner,
        handoff_consumer: HandoffConsumer,
        manual_compaction: ManualCompactionService | None = None,
    ) -> None:
        self.orchestrator = orchestrator
        self.teammates = teammates
        self.handoff_runner = handoff_runner
        self.handoff_consumer = handoff_consumer
        self.manual_compaction = manual_compaction

    async def close_handoff(self) -> None:
        if self.handoff_consumer is not None:
            await self.handoff_consumer.aclose()
            self.handoff_consumer = None
        self.handoff_runner = None

    def clear_orchestrator(self) -> None:
        self.orchestrator = None


class OperationRuntime:
    """Owns durable operation storage and terminal-operation delivery."""

    def __init__(self) -> None:
        self.store: OperationStore | None = None
        self.publisher: HttpOperationEventPublisher | None = None
        self.delivery: DurableOperationDelivery | None = None
        self.demo_operation: DeterministicOperation | None = None

    def install(
        self,
        *,
        store: OperationStore,
        publisher: HttpOperationEventPublisher,
        delivery: DurableOperationDelivery,
        demo_operation: DeterministicOperation,
    ) -> None:
        self.store = store
        self.publisher = publisher
        self.delivery = delivery
        self.demo_operation = demo_operation

    async def close(self) -> None:
        if self.demo_operation is not None:
            await self.demo_operation.aclose()
            self.demo_operation = None
        if self.publisher is not None:
            await self.publisher.aclose()
            self.publisher = None


class RunRegistries:
    """Owns the main and teammate run concurrency registries."""

    def __init__(self, max_concurrent_runs: int, redis_url: str) -> None:
        self._max_concurrent_runs = max_concurrent_runs
        self._redis_url = redis_url
        self.runs = RunRegistry(max_concurrent_runs=max_concurrent_runs)
        self.teammate_runs = RunRegistry(
            max_concurrent_runs=max_concurrent_runs,
            retain_cancellations=True,
        )

    def enable_durable_inflight(self) -> None:
        self.runs = RunRegistry(
            max_concurrent_runs=self._max_concurrent_runs,
            inflight=RedisInflightRunStore(self._redis_url),
        )

    async def close(self) -> None:
        await self.teammate_runs.aclose()
        await self.runs.aclose()
