"""#191 compaction observability audit fields and Prometheus metrics (TDD)."""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID, uuid4

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.compaction.model import CompactionConfig, ContextProjection, ProjectionSlot
from runtime.app.compaction.repository import InMemoryProjectionRepository
from runtime.app.context import ContextBudget
from runtime.app.events import NullEventWriter
from runtime.app.execution.stack import ExecutionStack
from runtime.app.graph import ReActGraph
from runtime.app.metrics import RuntimeMetrics
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import RuntimeMessage, RuntimeRunRequest


class ObservabilityModel(BaseChatModel):
    turns: list[AIMessage] = Field(default_factory=list)
    seen: list[list[BaseMessage]] = Field(default_factory=list)
    counter: int = 0

    @property
    def _llm_type(self) -> str:
        return "compaction-observability-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.counter += 1
        self.seen.append(list(messages))
        message = (
            self.turns.pop(0)
            if self.turns
            else AIMessage(content=f"观测回复 {self.counter}", id=f"obs-ai-{self.counter}")
        )
        message = message.model_copy(update={"id": f"obs-ai-{self.counter}"})
        return ChatResult(generations=[ChatGeneration(message=message)])


class FaultyObservabilityRepo:
    def __init__(self) -> None:
        self.inner = InMemoryProjectionRepository()
        self.fail_save = False

    async def save_candidate(
        self, projection: ContextProjection, slots: tuple[ProjectionSlot, ...]
    ) -> ContextProjection:
        if self.fail_save:
            raise ConnectionError("injected save_candidate failure")
        return await self.inner.save_candidate(projection, slots)

    async def get_projection(self, projection_id: UUID) -> ContextProjection | None:
        return await self.inner.get_projection(projection_id)

    async def get_active(self, thread_id: str) -> ContextProjection | None:
        return await self.inner.get_active(thread_id)

    async def activate(self, thread_id: str, projection_id: UUID) -> None:
        await self.inner.activate(thread_id, projection_id)


    async def restore_previous_active(
        self,
        thread_id: str,
        projection_id,
        previous,
    ) -> None:
        await self.inner.restore_previous_active(thread_id, projection_id, previous)

    async def list_projections(self, thread_id: str) -> list[ContextProjection]:
        return await self.inner.list_projections(thread_id)

    async def slots_for(self, projection_id: UUID) -> tuple[ProjectionSlot, ...]:
        return await self.inner.slots_for(projection_id)

    async def load_circuit(self, thread_id: str):
        return await self.inner.load_circuit(thread_id)

    async def save_circuit(self, circuit) -> None:
        await self.inner.save_circuit(circuit)


class ObservabilityHarness:
    def __init__(self, *, max_tokens: int = 3000, failure_threshold: int = 3) -> None:
        self.archive = InMemoryArchiveRecorder()
        self.repo = FaultyObservabilityRepo()
        self.budget = ContextBudget(max_tokens=max_tokens, tool_output_max_chars=12000)
        self.model = ObservabilityModel()
        self.config = CompactionConfig(
            trigger_fraction=0.70, tail_fraction=0.20, failure_threshold=failure_threshold
        )
        skills = SkillRegistry.default()
        catalog = ToolCatalog([])
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog))
        execution = ExecutionStack(
            llm=self.model,
            tools=None,
            skills=skills,
            catalog=catalog,
            policy=policy,
            events=NullEventWriter(),
            operations=None,
            archive=self.archive,
            declarations=None,
            context_budget=self.budget,
            compaction_config=self.config,
            projection_repository=self.repo,
        )
        self.compactor = execution.compactor
        assert self.compactor is not None
        graph = ReActGraph(
            self.model,
            execution=execution,
            checkpointer=InMemorySaver(),
        ).compile()
        self.graph = graph
        self.orchestrator = RunOrchestrator(graph, NullEventWriter(), archive=self.archive)

    async def turn(self, session_id: UUID, text: str, tag: str) -> None:
        request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=uuid4(),
            user_id=uuid4(),
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": text}]
            ),
            request_id=f"req-{tag}-{uuid4().hex[:8]}",
            actor_kind="main_assistant",
            actor_id="main",
        )
        await self.orchestrator.run(request, f"run-{tag}-{uuid4().hex[:8]}")

    @staticmethod
    def history_text(index: int, repeat: int = 90) -> str:
        return f"第{index}轮硬性约束：固化温度不得超过 {40 + index} 度。" + "背景记录" * repeat

    async def seed_long_history(
        self, session_id: UUID, turns: int = 3, repeat: int = 90
    ) -> None:
        for index in range(turns):
            await self.turn(
                session_id, self.history_text(index, repeat), f"seed-{index}"
            )


class TestCompactionAuditObservability:
    async def test_context_compacted_payload_exposes_tokens_ratio_duration_and_source(
        self,
    ) -> None:
        harness = ObservabilityHarness(max_tokens=3000)
        session_id = uuid4()
        await harness.seed_long_history(session_id, turns=3)

        records = await harness.archive.list_records(session_id)
        compacted = [r for r in records if r.kind == "context.compacted"]
        assert compacted, "expected at least one auto compaction on long session"
        payload = compacted[-1].payload
        assert payload["trigger_source"] == "auto"
        assert payload["tokens_before"] > payload["tokens_after"] > 0
        assert 0 < payload["compression_ratio"] < 1
        assert payload["compression_ratio"] == pytest.approx(
            payload["tokens_after"] / payload["tokens_before"], rel=1e-4
        )
        assert payload["duration_ms"] >= 0
        assert payload["from_fallback"] is False
        assert payload["sync_p95_target_ms"] == 500
        assert payload["checkpoint_rewritten"] is False
        assert payload["raw_records_retained"] is True

    async def test_failed_compaction_payload_exposes_duration_and_tokens_before(
        self,
    ) -> None:
        harness = ObservabilityHarness(max_tokens=3000)
        session_id = uuid4()
        await harness.seed_long_history(session_id, turns=1)
        harness.repo.fail_save = True

        await harness.turn(session_id, harness.history_text(9), "fail-turn")

        records = await harness.archive.list_records(session_id)
        failures = [r for r in records if r.kind == "context.compaction.failed"]
        assert failures
        payload = failures[-1].payload
        assert payload["reason_code"] == "projection_persist_failed"
        assert payload["fallback_view"] in ("previous_projection", "deterministic_trim")
        assert payload["duration_ms"] >= 0
        assert payload["tokens_before"] > 0
        assert "circuit_open" in payload
        assert "consecutive_failures" in payload


class TestCompactionPrometheusMetrics:
    @pytest.fixture(autouse=True)
    def clean_metrics(self):
        RuntimeMetrics.reset()
        yield
        RuntimeMetrics.reset()

    @staticmethod
    def samples(text: str, metric: str) -> list[tuple[dict[str, str], float]]:
        found: list[tuple[dict[str, str], float]] = []
        pattern = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([0-9.eE+-]+)$")
        for line in text.splitlines():
            match = pattern.match(line.strip())
            if not match or match.group(1) != metric:
                continue
            labels: dict[str, str] = {}
            raw_labels = (match.group(2) or "{}")[1:-1]
            if raw_labels:
                for pair in raw_labels.split(","):
                    key, value = pair.split("=", 1)
                    labels[key] = value.strip('"')
            found.append((labels, float(match.group(3))))
        return found

    @staticmethod
    def total_for(
        samples: list[tuple[dict[str, str], float]], **wanted: str
    ) -> float:
        return sum(
            value
            for labels, value in samples
            if all(labels.get(key) == val for key, val in wanted.items())
        )

    def assert_low_cardinality(self, text: str, prefix: str) -> None:
        for labels, _ in self.samples(text, prefix):
            assert "session_id" not in labels
            assert "thread_id" not in labels
            assert "projection_id" not in labels
        for line in text.splitlines():
            if line.startswith(prefix):
                assert 'session_id="' not in line
                assert 'thread_id="' not in line
                assert 'projection_id="' not in line

    async def test_success_metrics_expose_tokens_ratio_duration_and_source(self) -> None:
        harness = ObservabilityHarness(max_tokens=8000)
        session_id = uuid4()
        await harness.seed_long_history(session_id, turns=6, repeat=300)

        body = RuntimeMetrics.service().render()
        totals = self.samples(body, "sextans_compaction_total")
        success_count = self.total_for(
            totals, trigger_source="auto", outcome="success"
        )
        assert success_count >= 1

        compacted = [
            r
            for r in await harness.archive.list_records(session_id)
            if r.kind == "context.compacted"
        ]
        duration_samples = self.samples(
            body, "sextans_compaction_duration_seconds_count"
        )
        assert self.total_for(
            duration_samples, trigger_source="auto", outcome="success"
        ) == pytest.approx(len(compacted))
        bucket_samples = self.samples(
            body, "sextans_compaction_duration_seconds_bucket"
        )
        half_second = [
            value
            for labels, value in bucket_samples
            if labels.get("outcome") == "success"
            and labels.get("trigger_source") == "auto"
            and labels.get("le") in ("0.5", "0.5")
        ]
        assert half_second and half_second[0] >= 1

        before_sum = self.total_for(
            self.samples(body, "sextans_compaction_tokens_before_sum"),
            trigger_source="auto",
        )
        after_sum = self.total_for(
            self.samples(body, "sextans_compaction_tokens_after_sum"),
            trigger_source="auto",
        )
        assert before_sum > after_sum > 0
        ratio_sum = self.total_for(
            self.samples(body, "sextans_compaction_compression_ratio_sum"),
            trigger_source="auto",
        )
        assert 0 < ratio_sum < success_count
        self.assert_low_cardinality(body, "sextans_compaction_")

    async def test_failure_fallback_and_circuit_counts_are_queryable(self) -> None:
        harness = ObservabilityHarness(max_tokens=3000, failure_threshold=3)
        session_id = uuid4()
        harness.repo.fail_save = True
        state = {
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-circuit-obs",
            "request_id": "req-circuit-obs",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "messages": [
                HumanMessage(
                    content=harness.history_text(index), id=f"obs-cir-{index}"
                )
                for index in range(8)
            ],
        }
        for _ in range(5):
            await harness.compactor.view_for(
                state,
                "系统提示",
                [],
                thread_id=str(session_id),
                trigger_source="auto",
            )

        records = await harness.archive.list_records(session_id)
        failed_records = [
            r for r in records if r.kind == "context.compaction.failed"
        ]
        assert len(failed_records) == 3, "circuit opens after 3 failures and skips rest"
        open_failed = [r for r in failed_records if r.payload["circuit_open"]]
        assert len(open_failed) == 1

        body = RuntimeMetrics.service().render()
        failure_sum = self.total_for(
            self.samples(body, "sextans_compaction_failures_total"),
            trigger_source="auto",
            reason_code="projection_persist_failed",
        )
        assert failure_sum == pytest.approx(3)

        fallback_total = self.total_for(
            self.samples(body, "sextans_compaction_total"),
            trigger_source="auto",
            outcome="fallback_trim",
        ) + self.total_for(
            self.samples(body, "sextans_compaction_total"),
            trigger_source="auto",
            outcome="fallback_previous",
        )
        assert fallback_total == pytest.approx(3)

        circuit_open_total = self.total_for(
            self.samples(body, "sextans_compaction_circuit_open_total"),
            trigger_source="auto",
        )
        assert circuit_open_total == pytest.approx(1)
        circuit_skip_total = self.total_for(
            self.samples(body, "sextans_compaction_total"),
            trigger_source="auto",
            outcome="circuit_open",
        )
        assert circuit_skip_total >= 1

    async def test_manual_compaction_metrics_use_manual_trigger_source(self) -> None:
        harness = ObservabilityHarness(max_tokens=3000)
        session_id = uuid4()
        state = {
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-manual-obs",
            "request_id": "req-manual-obs",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "messages": [
                HumanMessage(
                    content=harness.history_text(index), id=f"obs-hm-{index}"
                )
                for index in range(8)
            ],
        }
        view = await harness.compactor.view_for(
            state,
            "系统提示",
            [],
            thread_id=str(session_id),
            trigger_source="manual",
            focus="观测指标手动压缩",
        )
        assert view is not None and view.compacted_now

        body = RuntimeMetrics.service().render()
        manual_success = self.total_for(
            self.samples(body, "sextans_compaction_total"),
            trigger_source="manual",
            outcome="success",
        )
        assert manual_success == pytest.approx(1)
