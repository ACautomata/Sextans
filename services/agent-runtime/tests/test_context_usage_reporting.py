from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.compaction.overflow import ProviderOverflowPolicy
from runtime.app.context import ContextBudget
from runtime.app.context_assembly import PromptAssembler
from runtime.app.context_usage import HttpContextUsageReporter
from runtime.app.execution.model_turn import AgentModelCall
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from sextans.common import InternalToken

L0_BLOCK = (
    '<memory_l0 version="0123456789abcdef" snapshot="'
    "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    '" source="agent_summary" readonly="true">\n'
    "只读自动注入，Agent 摘要非原始事实；"
    "核对事实请用 memory_search / memory_read 查阅原始记录。\n"
    '- kind=goal key="goal/main" version=2 pinned=true '
    "refs=[11111111-2222-3333-4444-555555555555]\n"
    "验证低温电解液添加剂配比\n"
    "</memory_l0>"
)


class StubL0Source:
    def __init__(self, block: str | None) -> None:
        self.block = block

    async def render(self, *, tenant_id: UUID, session_id: UUID) -> str | None:
        return self.block


class RecordingUsageReporter:
    def __init__(self, *, error: Exception | None = None, order: list[str] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error
        self.order = order if order is not None else []

    async def report(self, **details: Any) -> None:
        self.order.append("report")
        self.calls.append(details)
        if self.error is not None:
            raise self.error


class OrderedChatModel(BaseChatModel):
    """Chat model recording when one invocation happens relative to usage reporting."""

    order: list[str] = Field(default_factory=list)
    seen: list[list[AnyMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "ordered-context-usage-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    async def _agenerate(
        self,
        messages: list[AnyMessage],
        stop: list[str] | None = None,
        run_manager: Any | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.order.append("model")
        self.seen.append(list(messages))
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content="收到", id="ai-usage-1"))]
        )

    def _generate(
        self,
        messages: list[AnyMessage],
        stop: list[str] | None = None,
        run_manager: Any | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.order.append("model")
        self.seen.append(list(messages))
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content="收到", id="ai-usage-1"))]
        )


class UsageReportingHarness:
    def __init__(
        self,
        *,
        reporter: Any | None = None,
        l0_block: str | None = L0_BLOCK,
        catalog: ToolCatalog | None = None,
        budget: ContextBudget | None = None,
        order: list[str] | None = None,
    ) -> None:
        self.budget = budget or ContextBudget(max_tokens=60000, tool_output_max_chars=12000)
        self.catalog = catalog or ToolCatalog([])
        skills = SkillRegistry.default()
        self.archive = InMemoryArchiveRecorder()
        self.capture = ArchiveCapture(self.archive)
        self.assembler = PromptAssembler(
            self.catalog,
            SkillActivationCommands(skills),
            AgentPromptBuilder(skills),
            self.budget,
            self.capture,
            l0_source=StubL0Source(l0_block) if l0_block is not None else None,
        )
        self.model = OrderedChatModel(order=order if order is not None else [])
        if order is not None:
            # Share the caller's list so the test can observe report/model ordering.
            self.model.order = order
        self.call = AgentModelCall(
            self.model,
            self.assembler,
            self.capture,
            overflow_policy=ProviderOverflowPolicy(),
            usage_reporter=reporter,
        )

    def state(self, **overrides: Any) -> dict[str, Any]:
        session_id = uuid4()
        return {
            "messages": [HumanMessage(content="当前研发问题", id="msg-usage-1")],
            "session_id": str(session_id),
            "thread_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "request_id": "req-usage-1",
            "run_id": "run-usage-1",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            **overrides,
        }


class UsageServer:
    """Mock control-plane internal API recording context-usage reports."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.fail: Exception | None = None
        self.status_code = 202

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        return httpx.Response(self.status_code, json={"accepted": self.status_code == 202})


class TestHttpContextUsageReporter:
    async def test_posts_usage_with_runtime_scope_and_no_l0_budget(self) -> None:
        server = UsageServer()
        reporter = HttpContextUsageReporter(
            "http://control-plane.test",
            "shared-internal-secret",
            transport=httpx.MockTransport(server.handler),
        )
        session_id = str(uuid4())
        tenant_id = str(uuid4())
        user_id = str(uuid4())

        await reporter.report(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            request_id="req-report-1",
            actor_kind="main_assistant",
            actor_id="main",
            tokens=12345,
            input_budget_tokens=24000,
        )

        assert len(server.requests) == 1
        request = server.requests[0]
        assert request.method == "POST"
        assert request.url.path == f"/internal/research-tasks/{session_id}/context-usage"
        token = request.headers["Authorization"].removeprefix("Bearer ")
        claims = InternalToken.verify(
            token,
            secret="shared-internal-secret",
            required_scope="runtime:context-usage",
        )
        assert claims["tenant_id"] == tenant_id
        assert claims["user_id"] == user_id
        assert claims["session_id"] == session_id
        assert claims["request_id"] == "req-report-1"
        assert claims["actor_kind"] == "main_assistant"
        assert claims["actor_id"] == "main"
        body = json.loads(request.content)
        assert body == {"tokens": 12345, "input_budget_tokens": 24000}
        assert not any("memory" in key or "l0" in key for key in body)

    async def test_transport_failure_warns_without_raising(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = UsageServer()
        server.fail = httpx.ConnectError("control plane unreachable")
        reporter = HttpContextUsageReporter(
            "http://control-plane.test",
            "shared-internal-secret",
            transport=httpx.MockTransport(server.handler),
        )

        with caplog.at_level(logging.WARNING, logger="runtime.app.context_usage"):
            await reporter.report(
                tenant_id=str(uuid4()),
                user_id=str(uuid4()),
                session_id=str(uuid4()),
                request_id="req-report-fail",
                actor_kind="main_assistant",
                actor_id="main",
                tokens=10,
                input_budget_tokens=24000,
            )

        assert any(record.levelno == logging.WARNING for record in caplog.records)

    async def test_error_status_warns_without_raising(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = UsageServer()
        server.status_code = 500
        reporter = HttpContextUsageReporter(
            "http://control-plane.test",
            "shared-internal-secret",
            transport=httpx.MockTransport(server.handler),
        )

        with caplog.at_level(logging.WARNING, logger="runtime.app.context_usage"):
            await reporter.report(
                tenant_id=str(uuid4()),
                user_id=str(uuid4()),
                session_id=str(uuid4()),
                request_id="req-report-500",
                actor_kind="main_assistant",
                actor_id="main",
                tokens=10,
                input_budget_tokens=24000,
            )

        assert any(record.levelno == logging.WARNING for record in caplog.records)

    async def test_missing_identity_skips_the_call_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = UsageServer()
        reporter = HttpContextUsageReporter(
            "http://control-plane.test",
            "shared-internal-secret",
            transport=httpx.MockTransport(server.handler),
        )

        with caplog.at_level(logging.WARNING, logger="runtime.app.context_usage"):
            await reporter.report(
                tenant_id="",
                user_id=str(uuid4()),
                session_id=str(uuid4()),
                request_id="req-report-anon",
                actor_kind="main_assistant",
                actor_id="main",
                tokens=10,
                input_budget_tokens=24000,
            )

        assert server.requests == []
        assert any(record.levelno == logging.WARNING for record in caplog.records)


class TestModelCallContextUsageReporting:
    async def test_reports_fully_assembled_prompt_usage_before_the_model_call(self) -> None:
        order: list[str] = []
        reporter = RecordingUsageReporter(order=order)
        harness = UsageReportingHarness(
            reporter=reporter, catalog=ToolCatalog.default(), order=order
        )
        state = harness.state()
        schemas = harness.assembler.schemas_for(state)

        await harness.call.execute(state)

        assert order == ["report", "model"]
        assert len(reporter.calls) == 1
        reported = reporter.calls[0]
        assert reported["tenant_id"] == state["tenant_id"]
        assert reported["user_id"] == state["user_id"]
        assert reported["session_id"] == state["session_id"]
        assert reported["request_id"] == "req-usage-1"
        assert reported["actor_kind"] == "main_assistant"
        assert reported["actor_id"] == "main"
        assert reported["input_budget_tokens"] == 60000
        sent = harness.model.seen[0]
        system_prompt = str(sent[0].content)
        assert "<memory_l0" in system_prompt
        expected = (
            harness.budget.message_overhead_tokens
            + harness.budget.estimate_text(system_prompt)
            + harness.budget.estimate_text(
                json.dumps(schemas, ensure_ascii=False, default=str)
            )
            + sum(
                harness.budget.estimate_message(message)
                for message in sent
                if not isinstance(message, SystemMessage)
            )
        )
        assert reported["tokens"] == expected

    async def test_usage_counts_l0_block_tool_schemas_and_history(self) -> None:
        reporter = RecordingUsageReporter()
        full = UsageReportingHarness(reporter=reporter, catalog=ToolCatalog.default())
        state = full.state()
        await full.call.execute(state)
        full_usage = reporter.calls[0]["tokens"]

        no_l0_reporter = RecordingUsageReporter()
        no_l0 = UsageReportingHarness(
            reporter=no_l0_reporter, catalog=ToolCatalog.default(), l0_block=None
        )
        await no_l0.call.execute(dict(state))
        no_l0_usage = no_l0_reporter.calls[0]["tokens"]
        assert full_usage > no_l0_usage

        no_schema_reporter = RecordingUsageReporter()
        no_schema = UsageReportingHarness(reporter=no_schema_reporter, catalog=ToolCatalog([]))
        await no_schema.call.execute(dict(state))
        no_schema_usage = no_schema_reporter.calls[0]["tokens"]
        assert no_l0_usage > no_schema_usage

        short_reporter = RecordingUsageReporter()
        short = UsageReportingHarness(reporter=short_reporter, catalog=ToolCatalog([]))
        await short.call.execute(short.state())
        short_usage = short_reporter.calls[0]["tokens"]

        long_reporter = RecordingUsageReporter()
        long = UsageReportingHarness(reporter=long_reporter, catalog=ToolCatalog([]))
        await long.call.execute(
            long.state(
                messages=[
                    HumanMessage(content="历史对话" * 400, id="msg-history"),
                    HumanMessage(content="当前研发问题", id="msg-usage-1"),
                ]
            )
        )
        long_usage = long_reporter.calls[0]["tokens"]
        assert short_usage < long_usage

    async def test_usage_counts_the_goal_instruction_prefix_assembled_into_the_prompt(
        self,
    ) -> None:
        reporter = RecordingUsageReporter()
        harness = UsageReportingHarness(reporter=reporter, catalog=ToolCatalog.default())
        state = harness.state(
            goal={
                "id": str(uuid4()),
                "status": "running",
                "objective": "检索候选配方",
                "revision": 1,
            }
        )
        schemas = harness.assembler.schemas_for(state)

        await harness.call.execute(state)

        sent = harness.model.seen[0]
        assert any(
            isinstance(message, SystemMessage)
            and "你是当前研发任务的主助手" in str(message.content)
            for message in sent
        )
        system_prompt = next(
            str(message.content)
            for message in sent
            if isinstance(message, SystemMessage) and "<memory_l0" in str(message.content)
        )
        expected = (
            harness.budget.message_overhead_tokens
            + harness.budget.estimate_text(system_prompt)
            + harness.budget.estimate_text(
                json.dumps(schemas, ensure_ascii=False, default=str)
            )
            + sum(
                harness.budget.estimate_message(message)
                for message in sent
                if not (
                    isinstance(message, SystemMessage) and message.content == system_prompt
                )
            )
        )
        assert reporter.calls[0]["tokens"] == expected

    async def test_reporting_failure_warns_and_model_call_still_completes(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        reporter = RecordingUsageReporter(error=RuntimeError("control plane down"))
        harness = UsageReportingHarness(reporter=reporter)
        state = harness.state()

        with caplog.at_level(logging.WARNING, logger="runtime.app.execution.model_turn"):
            result = await harness.call.execute(state)

        assert len(reporter.calls) == 1
        assert len(harness.model.seen) == 1
        assert result["messages"][-1].content == "收到"
        assert any(record.levelno == logging.WARNING for record in caplog.records)

    async def test_http_reporter_failure_does_not_block_the_model_call(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = UsageServer()
        server.fail = httpx.ConnectError("control plane unreachable")
        reporter = HttpContextUsageReporter(
            "http://control-plane.test",
            "shared-internal-secret",
            transport=httpx.MockTransport(server.handler),
        )
        harness = UsageReportingHarness(reporter=reporter)
        state = harness.state()

        with caplog.at_level(logging.WARNING):
            result = await harness.call.execute(state)

        assert len(server.requests) == 1
        assert len(harness.model.seen) == 1
        assert result["messages"][-1].content == "收到"
        assert any(record.levelno == logging.WARNING for record in caplog.records)

    async def test_model_call_still_completes_without_a_usage_reporter(self) -> None:
        harness = UsageReportingHarness(reporter=None)
        state = harness.state()

        result = await harness.call.execute(state)

        assert len(harness.model.seen) == 1
        assert result["messages"][-1].content == "收到"
