from __future__ import annotations

import asyncio
import hashlib
import math
import os
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import uvicorn
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from minio import Minio
from psycopg_pool import AsyncConnectionPool
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.model import ArchiveActor, ArchiveDraft
from runtime.app.archive.postgres import PostgresArchiveRecorder
from runtime.app.archive.storage import MinioArchiveObjectStore
from runtime.app.compaction.model import CompactionConfig
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.projection_store import (
    PostgresArchiveContentReader,
    PostgresArchiveSequenceLookup,
    PostgresProjectionRepository,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route


class S3HttpObjectEndpoint:
    """Minimal in-process S3 HTTP endpoint exercised by the real MinIO SDK."""

    def __init__(self, bucket: str) -> None:
        self.bucket = bucket
        self.objects: dict[str, bytes] = {}
        self.object_get_count = 0
        self.base_url = ""
        self.server: uvicorn.Server | None = None
        self.task: asyncio.Task[None] | None = None

    async def _head_bucket(self, request: Request) -> Response:
        name = request.url.path.strip("/")
        return Response(status_code=200 if name == self.bucket else 404)

    async def _get_bucket(self, request: Request) -> Response:
        xml = b"<LocationConstraint>us-east-1</LocationConstraint>"
        return Response(status_code=200, content=xml, media_type="application/xml")

    async def _put_bucket(self, request: Request) -> Response:
        return Response(status_code=200)

    async def _get_object(self, request: Request) -> Response:
        self.object_get_count += 1
        key = request.path_params["key"]
        if key not in self.objects:
            xml = b"<Error><Code>NoSuchKey</Code><Message>missing</Message></Error>"
            return Response(status_code=404, content=xml, media_type="application/xml")
        return Response(
            status_code=200,
            content=self.objects[key],
            media_type="application/octet-stream",
        )

    async def _put_object(self, request: Request) -> Response:
        key = request.path_params["key"]
        body = await request.body()
        self.objects[key] = body
        etag = hashlib.md5(body).hexdigest()
        return Response(status_code=200, headers={"ETag": f'"{etag}"'})

    async def _delete_object(self, request: Request) -> Response:
        self.objects.pop(request.path_params["key"], None)
        return Response(status_code=204)

    def _app(self) -> Starlette:
        return Starlette(
            routes=[
                Route("/{bucket}", self._head_bucket, methods=["HEAD"]),
                Route("/{bucket}", self._get_bucket, methods=["GET"]),
                Route("/{bucket}", self._put_bucket, methods=["PUT"]),
                Route("/{bucket}/{key:path}", self._get_object, methods=["GET"]),
                Route("/{bucket}/{key:path}", self._put_object, methods=["PUT"]),
                Route("/{bucket}/{key:path}", self._delete_object, methods=["DELETE"]),
            ]
        )

    async def start(self) -> None:
        config = uvicorn.Config(
            self._app(),
            host="127.0.0.1",
            port=0,
            log_level="warning",
            lifespan="off",
        )
        self.server = uvicorn.Server(config)
        self.task = asyncio.create_task(self.server.serve())
        for _ in range(500):
            if self.server.started:
                break
            await asyncio.sleep(0.01)
        if not self.server.started:
            raise RuntimeError("S3 test endpoint did not start")
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self.server is not None and self.task is not None:
            self.server.should_exit = True
            await self.task


class LongSessionCompactionFixtures:
    def make_dsn(self, schema: str) -> str:
        settings = Settings.from_env()
        base = settings.database_url.replace("/sextans", "/" + os.environ["POSTGRES_TEST_DB"])
        return settings.__class__(
            database_url=base,
            redis_url=settings.redis_url,
            internal_jwt_secret=settings.internal_jwt_secret,
            llm=settings.llm,
        ).conninfo(schema)


pg_fixtures = LongSessionCompactionFixtures()


class TestLongSessionCompactionPerf:
    SEEDED_TOOL_RESULTS = 320
    INITIAL_COVERED_BLOCKS = 280
    MEASURED_ROUNDS = 20
    REPORT_UNIT = (
        "批次 B-{index:04d}-{slot:02d} 实测温度 {temp}.2 °C，附着力 9.2 MPa，"
        "膜厚 85 μm；拉伸强度 125.4 MPa，硬度 6H，含水率 0.35%。"
    )
    SYSTEM_PROMPT = "你是涂层材料研发助手，依据原始记录给出结论并遵守用户约束。"

    def _report_text(self, index: int) -> str:
        target_bytes = 100_000
        parts: list[str] = []
        size = 0
        slot = 0
        while size < target_bytes:
            piece = self.REPORT_UNIT.format(
                index=index, slot=slot % 23, temp=40 + ((index + slot) % 12)
            )
            parts.append(piece)
            size += len(piece.encode("utf-8"))
            slot += 1
        return "".join(parts)

    def _schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "measure_coating",
                    "description": "测量涂层硬度、附着力与膜厚并返回实测报告",
                    "parameters": {
                        "type": "object",
                        "properties": {"batch": {"type": "integer"}},
                        "required": ["batch"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search_raw_archive",
                    "description": "检索原始归档中的实验记录与实测读数",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                },
            },
        ]

    async def _measure_long_session(
        self,
        archive_pool: AsyncConnectionPool,
        checkpoint_pool: AsyncConnectionPool,
        *,
        measured_rounds: int,
    ) -> dict[str, Any]:
        stub = S3HttpObjectEndpoint(bucket="runtime-raw-bench")
        await stub.start()
        checkpoint_repo = PostgresProjectionRepository(checkpoint_pool)
        await checkpoint_repo.setup()
        try:
            minio_client = Minio(
                stub.base_url.split("://", 1)[1],
                access_key="minioadmin",
                secret_key="minioadmin",
                secure=False,
            )
            object_store = MinioArchiveObjectStore(minio_client, "runtime-raw-bench")
            recorder = PostgresArchiveRecorder(archive_pool, object_store)
            capture = ArchiveCapture(recorder)
            session_id = uuid4()
            tenant_id = uuid4()
            user_id = uuid4()
            thread_id = f"thread-long-{uuid4().hex[:12]}"
            state: dict[str, Any] = {
                "session_id": str(session_id),
                "thread_id": thread_id,
                "tenant_id": str(tenant_id),
                "user_id": str(user_id),
                "run_id": f"run-{uuid4().hex[:8]}",
                "request_id": f"req-{uuid4().hex[:8]}",
                "actor_kind": "main_assistant",
                "actor_id": "main",
                "messages": [],
            }
            actor = ArchiveActor(
                tenant_id=str(tenant_id),
                user_id=str(user_id),
                session_id=str(session_id),
                run_id=str(state["run_id"]),
                role="member",
                kind="main_assistant",
                id="main",
            )
            opening = HumanMessage(
                content=(
                    "研发目标：涂层配方筛选。约束：温度不得超过 80 度，"
                    "不得使用溶剂 S1，固化湿度不得超过 50%。"
                ),
                id=f"u-open-{session_id.hex[:8]}",
            )
            opening_res = await recorder.append(
                ArchiveDraft.create(
                    actor=actor,
                    kind="user.input",
                    correlation_id=opening.id,
                    payload={"message": opening.model_dump(mode="json")},
                )
            )
            blocks: list[list[AnyMessage]] = []
            record_ids: list[UUID] = []
            payload_bytes_total = 0
            for index in range(self.SEEDED_TOOL_RESULTS):
                call_id = f"call-ls-{session_id.hex[:8]}-{index:04d}"
                text = self._report_text(index)
                payload_bytes_total += len(text.encode("utf-8"))
                result = await recorder.append(
                    ArchiveDraft.create(
                        actor=actor,
                        kind="tool.result",
                        correlation_id=call_id,
                        payload={
                            "tool_call_id": call_id,
                            "tool_name": "measure_coating",
                            "output": {"report": text},
                        },
                    )
                )
                record_ids.append(result.record_id)
                ai_message = AIMessage(
                    content=f"第 {index} 批涂层样品检测完成。",
                    id=f"ai-{session_id.hex[:8]}-{index}",
                    tool_calls=[
                        {
                            "id": call_id,
                            "name": "measure_coating",
                            "args": {"batch": index},
                        }
                    ],
                )
                tool_message = ToolMessage(
                    content=text,
                    tool_call_id=call_id,
                    id=f"tool-{session_id.hex[:8]}-{index}",
                )
                blocks.append([ai_message, tool_message])

            all_messages: list[AnyMessage] = [opening]
            for pair in blocks:
                all_messages.extend(pair)
            capture.bind_message(state, opening, opening_res.record_id)
            for pair, record_id in zip(blocks, record_ids, strict=True):
                for message in pair:
                    capture.bind_message(state, message, record_id)
            state["messages"] = [opening] + [
                message for pair in blocks[: self.INITIAL_COVERED_BLOCKS] for message in pair
            ]

            budget = ContextBudget(max_tokens=300_000, tool_output_max_chars=500_000)
            one_block_tokens = sum(budget.estimate_message(message) for message in blocks[0])
            max_tokens = budget.input_budget_tokens
            tail_fraction = round((one_block_tokens + 2_000) / max_tokens, 6)
            tail_budget = int(tail_fraction * max_tokens)
            assert one_block_tokens < tail_budget < 2 * one_block_tokens
            schemas = self._schemas()
            compactor = ContextCompactor(
                config=CompactionConfig(trigger_fraction=0.90, tail_fraction=tail_fraction),
                repository=checkpoint_repo,
                sequence_lookup=PostgresArchiveSequenceLookup(archive_pool),
                trajectory=capture,
                context_budget=budget,
                content_reader=PostgresArchiveContentReader(archive_pool, object_store),
                algorithm_registry=AlgorithmRegistry.default(budget),
            )

            warmup_view = await compactor.view_for(
                state,
                self.SYSTEM_PROMPT,
                schemas,
                thread_id=thread_id,
                trigger_source="auto",
                force=True,
            )
            assert warmup_view is not None and warmup_view.compacted_now is True
            warmup_tokens_after = budget.estimate_prompt_tokens(
                warmup_view.system_prompt, schemas, warmup_view.messages
            )
            assert warmup_tokens_after <= budget.input_budget_tokens

            gets_after_warmup = stub.object_get_count
            warm_gets_per_round: list[int] = []
            warm_to_seqs: list[int] = []
            for round_index in range(measured_rounds):
                next_block = blocks[self.INITIAL_COVERED_BLOCKS + round_index]
                for message in next_block:
                    state["messages"].append(message)
                before_gets = stub.object_get_count
                view = await compactor.view_for(
                    state,
                    self.SYSTEM_PROMPT,
                    schemas,
                    thread_id=thread_id,
                    trigger_source="auto",
                    force=True,
                )
                warm_gets_per_round.append(stub.object_get_count - before_gets)
                assert view is not None and view.compacted_now is True
                view_tokens = budget.estimate_prompt_tokens(
                    view.system_prompt, schemas, view.messages
                )
                assert view_tokens <= budget.input_budget_tokens
                warm_to_seqs.append(view.projection.to_seq)

            records = await recorder.list_records(session_id)
            compacted_records = sorted(
                (r for r in records if r.kind == "context.compacted"),
                key=lambda r: r.sequence,
            )
            warm_durations = [float(r.payload["duration_ms"]) for r in compacted_records[1:]]
            all_durations = [float(r.payload["duration_ms"]) for r in compacted_records]
            sorted_durations = sorted(warm_durations)
            p95 = (
                sorted_durations[math.ceil(0.95 * len(sorted_durations)) - 1]
                if sorted_durations
                else float("inf")
            )
            return {
                "seeded_tool_results": self.SEEDED_TOOL_RESULTS,
                "avg_tool_result_bytes": payload_bytes_total / self.SEEDED_TOOL_RESULTS,
                "covered_tool_results_first_warm": self.INITIAL_COVERED_BLOCKS,
                "covered_tool_results_last_warm": self.INITIAL_COVERED_BLOCKS + measured_rounds - 1,
                "warm_sample_count": len(warm_durations),
                "warm_p50_ms": sorted_durations[len(sorted_durations) // 2]
                if sorted_durations
                else None,
                "warm_p95_ms": p95,
                "warm_max_ms": max(warm_durations) if warm_durations else None,
                "all_durations_ms": all_durations,
                "warm_gets_per_round": warm_gets_per_round,
                "warm_gets_total": sum(warm_gets_per_round),
                "seed_and_warmup_gets_total": gets_after_warmup,
                "warm_to_seqs": warm_to_seqs,
            }
        finally:
            await stub.stop()

    @pytest.fixture
    async def pg_pools(
        self,
    ) -> AsyncIterator[tuple[AsyncConnectionPool, AsyncConnectionPool]]:
        archive_pool = AsyncConnectionPool(
            pg_fixtures.make_dsn("session"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        checkpoint_pool = AsyncConnectionPool(
            pg_fixtures.make_dsn("runtime_checkpoint"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await archive_pool.open()
        await checkpoint_pool.open()
        try:
            async with checkpoint_pool.connection() as conn:
                await conn.execute("CREATE SCHEMA IF NOT EXISTS runtime_checkpoint")
            yield archive_pool, checkpoint_pool
        finally:
            await checkpoint_pool.close()
            await archive_pool.close()

    async def test_long_session_context_compacted_p95_and_bounded_reads(
        self,
        pg_pools: tuple[AsyncConnectionPool, AsyncConnectionPool],
    ) -> None:
        archive_pool, checkpoint_pool = pg_pools
        stats = await self._measure_long_session(
            archive_pool,
            checkpoint_pool,
            measured_rounds=self.MEASURED_ROUNDS,
        )
        summary = (
            f"samples={stats['warm_sample_count']} "
            f"p50={stats['warm_p50_ms']:.1f}ms "
            f"p95={stats['warm_p95_ms']:.1f}ms "
            f"max={stats['warm_max_ms']:.1f}ms "
            f"avg_bytes={stats['avg_tool_result_bytes']:.0f} "
            f"warm_gets_total={stats['warm_gets_total']}"
        )
        assert stats["warm_sample_count"] == self.MEASURED_ROUNDS, summary
        assert 90_000 <= stats["avg_tool_result_bytes"] <= 115_000, summary
        assert stats["warm_p95_ms"] <= 500.0, summary
        # Cached immutable archive objects must not be re-fetched for every
        # already-covered record on every advancing trigger.
        assert stats["warm_gets_total"] < self.INITIAL_COVERED_BLOCKS, summary
