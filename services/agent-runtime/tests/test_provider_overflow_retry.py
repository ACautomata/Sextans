from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field, PrivateAttr
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.compaction.model import CompactionConfig
from runtime.app.compaction.overflow import ProviderOverflowPolicy
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import (
    InMemoryProjectionRepository,
    RecorderArchiveSequenceLookup,
    TrajectoryContentReader,
)
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.context import ContextBudget
from runtime.app.context_assembly import PromptAssembler
from runtime.app.execution.model_turn import AgentModelCall
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from sextans.llm.provider.errors import ProviderUnavailableError
from sextans.llm.provider.provider import ProviderObservationError


class OverflowThenReplyModel(BaseChatModel):
    """Scripted chat model failing the first N calls and answering afterwards."""

    failures: list[Exception] = Field(default_factory=list)
    reply: str = "重试后的回答"
    seen: list[list[AnyMessage]] = Field(default_factory=list)
    _observations: list[Any] = PrivateAttr(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "overflow-then-reply"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def drain_observed_interactions(self) -> tuple[Any, ...]:
        drained = tuple(self._observations)
        self._observations.clear()
        return drained

    async def _agenerate(
        self,
        messages: list[AnyMessage],
        stop: list[str] | None = None,
        run_manager: Any | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.seen.append(list(messages))
        attempt = len(self.seen)
        self._observations.append(
            {"phase": "provider_call", "raw": {"attempt": attempt}}
        )
        if attempt <= len(self.failures):
            raise self.failures[attempt - 1]
        message = AIMessage(content=self.reply, id=f"ai-overflow-{attempt}")
        return ChatResult(generations=[ChatGeneration(message=message)])

    def _generate(
        self,
        messages: list[AnyMessage],
        stop: list[str] | None = None,
        run_manager: Any | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        message = AIMessage(content=self.reply)
        return ChatResult(generations=[ChatGeneration(message=message)])


class CodedOverflowError(RuntimeError):
    """Provider error carrying a structured code attribute instead of text."""

    def __init__(self, code: str) -> None:
        super().__init__("request rejected by upstream endpoint")
        self.code = code


class OverflowRetryFixtures:
    def make_stack(
        self,
        *,
        model: BaseChatModel,
        max_tokens: int = 8000,
        with_compaction: bool = True,
    ) -> tuple[
        AgentModelCall, InMemoryArchiveRecorder, InMemoryProjectionRepository, ArchiveCapture
    ]:
        budget = ContextBudget(max_tokens=max_tokens)
        archive = InMemoryArchiveRecorder()
        capture = ArchiveCapture(archive)
        repo = InMemoryProjectionRepository()
        compactor = None
        if with_compaction:
            compactor = ContextCompactor(
                config=CompactionConfig(trigger_fraction=0.70, tail_fraction=0.20),
                repository=repo,
                sequence_lookup=RecorderArchiveSequenceLookup(archive),
                trajectory=capture,
                context_budget=budget,
                content_reader=TrajectoryContentReader(capture),
                algorithm_registry=AlgorithmRegistry.default(budget),
            )
        skills = SkillRegistry.default()
        assembler = PromptAssembler(
            ToolCatalog([]),
            SkillActivationCommands(skills),
            AgentPromptBuilder(skills),
            budget,
            capture,
            compaction=compactor,
        )
        agent_call = AgentModelCall(
            model,
            assembler,
            capture,
            overflow_policy=ProviderOverflowPolicy(),
        )
        return agent_call, archive, repo, capture

    def overflow_error(
        self, detail: str = "maximum context length is 8192 tokens"
    ) -> ProviderUnavailableError:
        return ProviderUnavailableError(
            f'upstream returned HTTP 400: {{"error":{{"message":"This model\'s '
            f'{detail}. Please reduce the length of the messages.",'
            f'"type":"invalid_request_error","code":"context_length_exceeded"}}}}'
        )

    def below_trigger_state(self, session_id: Any) -> dict[str, Any]:
        items: list[AnyMessage] = []
        for index in range(12):
            items.append(
                HumanMessage(
                    content=f"第{index}轮补充约束与数据：" + "参" * 150,
                    id=f"of-human-{index}",
                )
            )
            items.append(
                AIMessage(content=f"第{index}轮阶段结论：" + "答" * 75, id=f"of-ai-{index}")
            )
        items.append(
            HumanMessage(
                content="最新问题：当前溶剂体系是什么？", id="of-latest"
            )
        )
        return {
            "messages": items,
            "session_id": str(session_id),
            "thread_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-overflow",
            "request_id": "req-overflow",
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }

class TestProviderOverflowPolicy:
    def test_recognizes_context_window_overflow_errors_and_cause_chains(self) -> None:
        policy = ProviderOverflowPolicy()
        causes: list[BaseException] = [
            ProviderUnavailableError("This model's maximum context length is 128000 tokens."),
            ProviderUnavailableError(
                'returned HTTP 400: {"error":{"code":"context_length_exceeded",'
                '"message":"too many tokens"}}'
            ),
            ProviderUnavailableError("prompt is too long: 213000 tokens > 200000 maximum"),
            RuntimeError("The input token count exceeds the maximum number of tokens allowed."),
            RuntimeError("context window exceeded for this request"),
            CodedOverflowError("context_window_exceeded"),
        ]
        for exc in causes:
            assert policy.is_context_overflow(exc) is True, exc

        inner = ProviderUnavailableError("context length exceeded")
        wrapped = ProviderObservationError((), inner)
        assert policy.is_context_overflow(wrapped) is True

        chained = RuntimeError("model call failed")
        chained.__cause__ = inner
        assert policy.is_context_overflow(chained) is True

    def test_rejects_non_overflow_errors_precisely(self) -> None:
        policy = ProviderOverflowPolicy()
        non_overflow: list[BaseException] = [
            ProviderUnavailableError(
                'returned HTTP 400: {"error":{"message":"Invalid value for max_tokens parameter"}}'
            ),
            RuntimeError("max_tokens must be less than 4096"),
            ProviderUnavailableError("returned HTTP 429: rate limit reached, retry after 1s"),
            ProviderUnavailableError("returned HTTP 401: invalid api key"),
            ProviderUnavailableError("returned HTTP 403: permission denied"),
            TimeoutError("request timed out"),
            RuntimeError("connection timed out"),
            ProviderUnavailableError("connection failed: connection refused"),
            RuntimeError("boom"),
            ValueError("context object is invalid"),
        ]
        for exc in non_overflow:
            assert policy.is_context_overflow(exc) is False, exc


class TestAgentModelCallOverflowRetry:
    async def test_context_overflow_forces_compaction_and_retries_same_path_once(self) -> None:
        fixtures = OverflowRetryFixtures()
        overflow = fixtures.overflow_error()
        model = OverflowThenReplyModel(failures=[overflow])
        agent_call, archive, repo, capture = fixtures.make_stack(model=model)
        session_id = uuid4()
        state = fixtures.below_trigger_state(session_id)
        await capture.ensure_messages(state)
        baseline = await archive.list_records(session_id)

        result = await agent_call.execute(state)

        assert result["messages"][0].content == "重试后的回答"
        assert len(model.seen) == 2
        first_derived = [
            m for m in model.seen[0] if m.additional_kwargs.get("derived_context")
        ]
        second_derived = [
            m for m in model.seen[1] if m.additional_kwargs.get("derived_context")
        ]
        assert first_derived == []
        assert len(second_derived) == 1
        first_chars = sum(len(str(m.content)) for m in model.seen[0])
        second_chars = sum(len(str(m.content)) for m in model.seen[1])
        assert second_chars < first_chars

        records = await archive.list_records(session_id)
        compacted = [r for r in records if r.kind == "context.compacted"]
        assert len(compacted) == 1
        assert [r for r in records if r.kind == "context.compaction.failed"] == []
        requests = [r for r in records if r.kind == "model.request"]
        assert len(requests) == 2
        assert "context_projection" not in requests[0].payload
        assert "context_projection" in requests[1].payload
        errors = [r for r in records if r.kind == "model.error"]
        assert len(errors) == 1
        assert errors[0].payload["type"] == type(overflow).__name__
        base_responses = len([r for r in baseline if r.kind == "model.response"])
        assert (
            len([r for r in records if r.kind == "model.response"]) - base_responses == 1
        )
        interactions = [r.payload["raw"] for r in records if r.kind == "model.interaction"]
        assert interactions == [
            {"phase": "provider_call", "raw": {"attempt": 1}},
            {"phase": "provider_call", "raw": {"attempt": 2}},
        ]
        active = await repo.get_active(str(session_id))
        assert active is not None

    async def test_persistent_overflow_retries_only_once_and_raises_last_error(self) -> None:
        fixtures = OverflowRetryFixtures()
        first_error = fixtures.overflow_error("maximum context length is 8192 tokens")
        second_error = fixtures.overflow_error("maximum context length is 8192 tokens (retry)")
        model = OverflowThenReplyModel(failures=[first_error, second_error])
        agent_call, archive, repo, capture = fixtures.make_stack(model=model)
        session_id = uuid4()
        state = fixtures.below_trigger_state(session_id)
        await capture.ensure_messages(state)
        baseline = await archive.list_records(session_id)

        with pytest.raises(ProviderUnavailableError) as exc_info:
            await agent_call.execute(state)

        assert exc_info.value is second_error
        assert len(model.seen) == 2
        records = await archive.list_records(session_id)
        assert len([r for r in records if r.kind == "context.compacted"]) == 1
        assert len([r for r in records if r.kind == "model.error"]) == 2
        base_responses = len([r for r in baseline if r.kind == "model.response"])
        assert len([r for r in records if r.kind == "model.response"]) == base_responses
        interactions = [r.payload["raw"] for r in records if r.kind == "model.interaction"]
        assert interactions == [
            {"phase": "provider_call", "raw": {"attempt": 1}},
            {"phase": "provider_call", "raw": {"attempt": 2}},
        ]

    async def test_non_overflow_errors_are_not_retried_and_unchanged(self) -> None:
        fixtures = OverflowRetryFixtures()
        errors: list[Exception] = [
            ProviderUnavailableError("returned HTTP 429: rate limit reached"),
            ProviderUnavailableError(
                'returned HTTP 400: {"error":{"message":"Invalid value for max_tokens"}}'
            ),
            TimeoutError("request timed out"),
            RuntimeError("boom"),
        ]
        for error in errors:
            model = OverflowThenReplyModel(failures=[error])
            agent_call, archive, repo, capture = fixtures.make_stack(model=model)
            session_id = uuid4()
            state = fixtures.below_trigger_state(session_id)
            await capture.ensure_messages(state)
            baseline = await archive.list_records(session_id)

            with pytest.raises(Exception) as exc_info:
                await agent_call.execute(state)

            assert exc_info.value is error
            assert len(model.seen) == 1
            records = await archive.list_records(session_id)
            assert len([r for r in records if r.kind == "model.error"]) == 1
            assert [r for r in records if r.kind == "context.compacted"] == []
            assert [r for r in records if r.kind == "model.response"] == [
                r for r in baseline if r.kind == "model.response"
            ]

    async def test_overflow_without_compactor_does_not_retry(self) -> None:
        fixtures = OverflowRetryFixtures()
        overflow = fixtures.overflow_error()
        model = OverflowThenReplyModel(failures=[overflow])
        agent_call, archive, repo, capture = fixtures.make_stack(model=model, with_compaction=False)
        session_id = uuid4()
        state = fixtures.below_trigger_state(session_id)
        await capture.ensure_messages(state)

        with pytest.raises(ProviderUnavailableError) as exc_info:
            await agent_call.execute(state)

        assert exc_info.value is overflow
        assert len(model.seen) == 1
