from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from minio import Minio
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from runtime.app.archive.capacity import ArchiveCapacityPolicy
from runtime.app.archive.postgres import PostgresArchiveRecorder
from runtime.app.archive.repository import RawObjectStore
from runtime.app.archive.storage import MinioArchiveObjectStore
from runtime.app.compaction.model import BackfillRequest
from runtime.app.compaction.rebuild import ProjectionRebuilder
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction_migrations import PostgresProjectionMigrator
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.projection_api import BackfillProjectionHttpResponse
from runtime.app.projection_store import PostgresProjectionRepository


@dataclass(frozen=True)
class ProjectionTaskConfig:
    """Typed configuration for one projection migration or backfill task run."""

    command: str
    session_id: UUID | None = None
    thread_id: str | None = None
    actor_kind: str = "main_assistant"
    actor_id: str = "main"
    algorithm_version: str | None = None
    ranges: tuple[tuple[int, int], ...] = ()
    activate: bool = False
    dry_run: bool = False
    target_version: int | None = None
    rollback_target: int | None = None

    def to_backfill_request(self) -> BackfillRequest:
        if self.session_id is None or self.thread_id is None:
            raise ValueError("backfill requires SESSION_ID and THREAD_ID")
        return BackfillRequest(
            session_id=self.session_id,
            thread_id=self.thread_id,
            ranges=self.ranges,
            actor_kind=self.actor_kind,
            actor_id=self.actor_id,
            algorithm_version=self.algorithm_version,
            activate=self.activate,
            dry_run=self.dry_run,
        )

    @classmethod
    def from_env(
        cls, command: str, env: Mapping[str, str]
    ) -> ProjectionTaskConfig:
        if command in ("migrate", "rollback"):
            target_version = cls._optional_int(env.get("TARGET_VERSION"), "TARGET_VERSION")
            rollback_raw = env.get("ROLLBACK_TARGET", "").strip()
            if command == "rollback" and not rollback_raw:
                rollback_raw = "0"
            rollback_target = cls._optional_int(rollback_raw, "ROLLBACK_TARGET")
            return cls(
                command=command,
                target_version=target_version,
                rollback_target=rollback_target,
            )
        if command != "backfill":
            raise ValueError(f"unknown projection task command {command!r}")

        raw_session = env.get("SESSION_ID", "").strip()
        if not raw_session:
            raise ValueError("projection backfill requires SESSION_ID")
        session_id = UUID(raw_session)
        thread_id = env.get("THREAD_ID", "").strip() or str(session_id)
        actor_kind = env.get("ACTOR_KIND", "main_assistant").strip() or "main_assistant"
        actor_id = env.get("ACTOR_ID", "main").strip() or "main"
        activate = cls._bool_value(env.get("ACTIVATE", "false"))
        dry_run = cls._bool_value(env.get("DRY_RUN", "false"))
        if activate and dry_run:
            raise ValueError("dry_run backfill cannot activate projections")
        return cls(
            command=command,
            session_id=session_id,
            thread_id=thread_id,
            actor_kind=actor_kind,
            actor_id=actor_id,
            algorithm_version=env.get("ALGORITHM_VERSION") or None,
            ranges=cls._parse_ranges(env.get("RANGES", "")),
            activate=activate,
            dry_run=dry_run,
        )

    @staticmethod
    def _optional_int(raw: str | None, name: str) -> int | None:
        if raw is None or not raw.strip():
            return None
        try:
            return int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer, got {raw!r}") from exc

    @staticmethod
    def _bool_value(raw: str) -> bool:
        normalized = raw.strip().lower()
        if normalized in ("1", "true", "yes"):
            return True
        if normalized in ("", "0", "false", "no"):
            return False
        raise ValueError(f"expected boolean flag, got {raw!r}")

    @staticmethod
    def _parse_ranges(raw: str) -> tuple[tuple[int, int], ...]:
        ranges: list[tuple[int, int]] = []
        for part in raw.split(","):
            item = part.strip()
            if not item:
                continue
            pieces = item.split(":")
            if len(pieces) != 2:
                raise ValueError(f"range {item!r} must use from_seq:to_seq format")
            try:
                ranges.append((int(pieces[0]), int(pieces[1])))
            except ValueError as exc:
                raise ValueError(f"range {item!r} must contain integers") from exc
        return tuple(ranges)


class ProjectionTaskRunner:
    """Executes projection migration and backfill tasks against configured services."""

    def __init__(
        self,
        settings: Settings,
        *,
        objects: RawObjectStore | None = None,
    ) -> None:
        self._settings = settings
        self._objects = objects

    async def run_migrate(self, config: ProjectionTaskConfig) -> dict[str, Any]:
        pool = await self._open_pool("runtime_checkpoint", dict_rows=True)
        try:
            migrator = PostgresProjectionMigrator(pool)
            if config.rollback_target is not None:
                versions = await migrator.rollback(config.rollback_target)
                action = "rollback"
            else:
                versions = await migrator.migrate(config.target_version)
                action = "migrate"
        finally:
            await pool.close()
        return {"command": action, "applied_versions": versions}

    async def run_backfill(self, config: ProjectionTaskConfig) -> dict[str, Any]:
        settings = self._settings
        objects = self._objects
        if objects is None:
            objects = MinioArchiveObjectStore(
                Minio(
                    settings.minio_endpoint,
                    access_key=settings.minio_access_key,
                    secret_key=settings.minio_secret_key,
                    secure=settings.minio_secure,
                ),
                settings.raw_archive_bucket,
            )
        cp_pool = await self._open_pool("runtime_checkpoint", dict_rows=True)
        archive_pool = await self._open_pool("session", dict_rows=False)
        try:
            recorder = PostgresArchiveRecorder(
                archive_pool,
                objects,
                ArchiveCapacityPolicy(
                    settings.archive_warning_bytes,
                    settings.archive_fail_closed_bytes,
                ),
            )
            budget = ContextBudget(
                max_tokens=settings.context_max_tokens,
                tool_output_max_chars=settings.tool_output_max_chars,
                window_tokens=settings.context_window_tokens,
                output_reserve_tokens=settings.llm.max_output_tokens,
            )
            rebuilder = ProjectionRebuilder(
                repository=PostgresProjectionRepository(cp_pool),
                archive=recorder,
                registry=AlgorithmRegistry.default(budget),
            )
            batch = await rebuilder.backfill(config.to_backfill_request())
            return BackfillProjectionHttpResponse.from_batch(batch).model_dump(
                mode="json"
            )
        finally:
            await archive_pool.close()
            await cp_pool.close()

    async def _open_pool(self, schema: str, *, dict_rows: bool) -> AsyncConnectionPool:
        kwargs: dict[str, Any] = {"autocommit": True, "prepare_threshold": 0}
        if dict_rows:
            kwargs["row_factory"] = dict_row
        pool = AsyncConnectionPool(
            conninfo=self._settings.conninfo(schema),
            open=False,
            check=AsyncConnectionPool.check_connection,
            max_idle=30,
            kwargs=kwargs,
        )
        await pool.open()
        return pool


def main() -> None:
    args = sys.argv[1:]
    if len(args) != 1 or args[0] not in ("migrate", "rollback", "backfill"):
        print(
            "usage: python -m runtime.app.projection_tasks "
            "{migrate|rollback|backfill}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    command = args[0]
    settings = Settings.from_env()
    config = ProjectionTaskConfig.from_env(command, os.environ)
    runner = ProjectionTaskRunner(settings)
    coroutine = (
        runner.run_backfill(config)
        if command == "backfill"
        else runner.run_migrate(config)
    )
    summary = asyncio.run(coroutine)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
