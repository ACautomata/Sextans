from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
from runtime.app.mcp.client import (
    FailureKind,
    McpCallBudgetConfigError,
    McpServerConfig,
    McpTool,
    McpToolClient,
    TransportFailureClassifier,
)
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.tools import ToolContext

SECRET = "test-internal-jwt-secret-for-runtime-mcp"
CONTEXT = ToolContext(
    tenant_id="0190f000-0000-7000-8000-000000000001",
    user_id="0190f000-0000-7000-8000-000000000002",
    session_id="0190f000-0000-7000-8000-000000000003",
    request_id="req-budget",
    tool_call_id="call-budget",
)
TOLERANCE_SECONDS = 1e-6


@dataclass
class FakeText:
    text: str


@dataclass
class FakeResult:
    is_error: bool = False
    structured_content: dict[str, Any] | None = None
    content: list[Any] = field(default_factory=list)


@dataclass
class ScriptedStep:
    duration: float
    error: BaseException | None = None
    result: FakeResult | None = None


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeSleep:
    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        self._clock.advance(seconds)


class FakeMcpClient:
    def __init__(self, factory: FakeClientFactory, token: str) -> None:
        self._factory = factory
        self.token = token

    async def __aenter__(self) -> FakeMcpClient:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def call_tool_mcp(self, name: str, arguments: dict[str, Any]) -> FakeResult:
        self._factory.calls.append((name, arguments))
        if not self._factory.steps:
            raise AssertionError("transport was called more times than scripted")
        step = self._factory.steps.pop(0)
        self._factory.clock.advance(step.duration)
        if step.error is not None:
            raise step.error
        assert step.result is not None
        return step.result


class FakeClientFactory:
    def __init__(self, clock: FakeClock, steps: list[ScriptedStep]) -> None:
        self.clock = clock
        self.steps = list(steps)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, server: McpServerConfig, token: str) -> FakeMcpClient:
        return FakeMcpClient(self, token)


class TestMcpCallBudget:
    def make_client(
        self,
        factory: FakeClientFactory,
        clock: FakeClock,
        sleep: FakeSleep,
        **overrides: Any,
    ) -> McpToolClient:
        server = McpServerConfig(
            name=overrides.pop("name", "compound"),
            url="http://compound.local/mcp",
            scope=overrides.pop("scope", "mcp:compound"),
            timeout_seconds=overrides.pop("timeout_seconds", 3.0),
            max_retries=overrides.pop("max_retries", 2),
            retry_backoff_seconds=overrides.pop("retry_backoff_seconds", 0.0),
            call_budget_seconds=overrides.pop("call_budget_seconds", 10.0),
        )
        assert not overrides
        return McpToolClient(
            server, SECRET, client_factory=factory, sleep=sleep, clock=clock
        )

    async def test_total_elapsed_stays_within_call_budget_with_fake_clock_and_sleep(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        factory = FakeClientFactory(clock, [ScriptedStep(3.0, error=TimeoutError())] * 6)
        client = self.make_client(
            factory,
            clock,
            sleep,
            timeout_seconds=3.0,
            max_retries=5,
            retry_backoff_seconds=1.0,
            call_budget_seconds=10.0,
        )

        payload = await client.call_tool("search_compounds", {"query": "x"}, CONTEXT)

        assert payload["ok"] is False
        assert payload["error"]["code"] == "TIMEOUT"
        assert clock.now <= 10.0 + TOLERANCE_SECONDS
        assert len(factory.calls) == 2
        assert sleep.calls == [1.0]
        assert 3.0 * len(factory.calls) + sum(sleep.calls) <= 10.0

    async def test_skips_retry_and_backoff_when_remaining_budget_is_too_small(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        factory = FakeClientFactory(clock, [ScriptedStep(5.0, error=TimeoutError())] * 2)
        client = self.make_client(
            factory,
            clock,
            sleep,
            timeout_seconds=5.0,
            max_retries=3,
            retry_backoff_seconds=2.0,
            call_budget_seconds=7.0,
        )

        payload = await client.call_tool("search_compounds", {"query": "x"}, CONTEXT)

        assert payload["error"]["code"] == "TIMEOUT"
        assert len(factory.calls) == 1
        assert sleep.calls == []
        assert clock.now <= 7.0 + TOLERANCE_SECONDS

    async def test_backoff_never_sleeps_past_deadline(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        factory = FakeClientFactory(
            clock, [ScriptedStep(3.0, error=ConnectionError("refused"))] * 2
        )
        client = self.make_client(
            factory,
            clock,
            sleep,
            timeout_seconds=3.0,
            max_retries=3,
            retry_backoff_seconds=5.0,
            call_budget_seconds=7.0,
        )

        payload = await client.call_tool("search_compounds", {"query": "x"}, CONTEXT)

        assert payload["error"]["code"] == "UPSTREAM_UNAVAILABLE"
        assert len(factory.calls) == 1
        assert sleep.calls == []
        assert clock.now <= 7.0 + TOLERANCE_SECONDS

    async def test_knowledge_timeout_does_not_retry_within_default_budget(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        factory = FakeClientFactory(clock, [ScriptedStep(35.0, error=TimeoutError())] * 3)
        client = self.make_client(
            factory,
            clock,
            sleep,
            name="knowledge",
            scope="mcp:knowledge",
            timeout_seconds=35.0,
            max_retries=2,
            retry_backoff_seconds=0.2,
            call_budget_seconds=40.0,
        )

        payload = await client.call_tool("search_knowledge", {"query": "x"}, CONTEXT)

        assert payload["ok"] is False
        assert payload["error"]["code"] == "TIMEOUT"
        assert len(factory.calls) == 1
        assert sleep.calls == []
        assert clock.now <= 40.0 + TOLERANCE_SECONDS

    async def test_connection_failure_is_retried_even_for_non_idempotent_calls(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        success = FakeResult(structured_content={"ok": True, "task_id": "t1"})
        factory = FakeClientFactory(
            clock,
            [
                ScriptedStep(0.0, error=ConnectionError("refused")),
                ScriptedStep(0.0, error=ConnectionError("refused")),
                ScriptedStep(0.0, result=success),
            ],
        )
        client = self.make_client(
            factory,
            clock,
            sleep,
            timeout_seconds=1.0,
            max_retries=2,
            retry_backoff_seconds=0.0,
            call_budget_seconds=4.0,
        )

        payload = await client.call_tool(
            "update_team_task", {"task_id": "t1"}, CONTEXT, replay_safe=False
        )

        assert payload == {"ok": True, "task_id": "t1"}
        assert len(factory.calls) == 3

    async def test_read_timeout_is_not_replayed_for_non_idempotent_calls(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        success = FakeResult(structured_content={"ok": True})
        factory = FakeClientFactory(
            clock,
            [
                ScriptedStep(0.5, error=TimeoutError()),
                ScriptedStep(0.0, result=success),
            ],
        )
        client = self.make_client(
            factory,
            clock,
            sleep,
            timeout_seconds=3.0,
            max_retries=2,
            retry_backoff_seconds=0.0,
            call_budget_seconds=8.0,
        )

        payload = await client.call_tool(
            "update_team_task", {"task_id": "t1"}, CONTEXT, replay_safe=False
        )

        assert payload["ok"] is False
        assert payload["error"]["code"] == "TIMEOUT"
        assert len(factory.calls) == 1

    async def test_read_timeout_is_retried_for_replay_safe_calls_then_succeeds(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        success = FakeResult(structured_content={"ok": True, "items": [], "total": 0})
        factory = FakeClientFactory(
            clock,
            [
                ScriptedStep(0.5, error=TimeoutError()),
                ScriptedStep(0.1, result=success),
            ],
        )
        client = self.make_client(
            factory,
            clock,
            sleep,
            timeout_seconds=3.0,
            max_retries=2,
            retry_backoff_seconds=0.2,
            call_budget_seconds=8.0,
        )

        payload = await client.call_tool("search_compounds", {"query": "x"}, CONTEXT)

        assert payload == {"ok": True, "items": [], "total": 0}
        assert len(factory.calls) == 2
        assert sleep.calls == [0.2]

    async def test_server_5xx_is_retried_for_replay_safe_calls_but_not_non_idempotent(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        success = FakeResult(structured_content={"ok": True})
        safe_factory = FakeClientFactory(
            clock,
            [
                ScriptedStep(0.0, error=FakeHttpStatusError(503)),
                ScriptedStep(0.0, result=success),
            ],
        )
        safe_client = self.make_client(
            safe_factory,
            clock,
            sleep,
            timeout_seconds=1.0,
            max_retries=2,
            retry_backoff_seconds=0.0,
            call_budget_seconds=4.0,
        )
        payload = await safe_client.call_tool("search_compounds", {"query": "x"}, CONTEXT)
        assert payload == {"ok": True}
        assert len(safe_factory.calls) == 2

        single_clock = FakeClock()
        single_sleep = FakeSleep(single_clock)
        single_factory = FakeClientFactory(
            single_clock,
            [
                ScriptedStep(0.0, error=FakeHttpStatusError(500)),
                ScriptedStep(0.0, result=success),
            ],
        )
        single_client = self.make_client(
            single_factory,
            single_clock,
            single_sleep,
            timeout_seconds=1.0,
            max_retries=2,
            retry_backoff_seconds=0.0,
            call_budget_seconds=4.0,
        )
        single_payload = await single_client.call_tool(
            "update_team_task", {"task_id": "t1"}, CONTEXT, replay_safe=False
        )
        assert single_payload["ok"] is False
        assert single_payload["error"]["code"] == "UPSTREAM_UNAVAILABLE"
        assert single_payload["error"]["retryable"] is True
        assert len(single_factory.calls) == 1

    async def test_server_error_result_is_retried_only_for_replay_safe_calls(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        server_error = FakeResult(is_error=True, content=[FakeText(text="internal server error")])
        success = FakeResult(structured_content={"ok": True})
        factory = FakeClientFactory(
            clock,
            [
                ScriptedStep(0.0, result=server_error),
                ScriptedStep(0.0, result=success),
            ],
        )
        client = self.make_client(
            factory,
            clock,
            sleep,
            timeout_seconds=1.0,
            max_retries=2,
            retry_backoff_seconds=0.0,
            call_budget_seconds=4.0,
        )

        payload = await client.call_tool("search_compounds", {"query": "x"}, CONTEXT)

        assert payload == {"ok": True}
        assert len(factory.calls) == 2

        single_clock = FakeClock()
        single_factory = FakeClientFactory(
            single_clock,
            [
                ScriptedStep(0.0, result=server_error),
                ScriptedStep(0.0, result=success),
            ],
        )
        single_client = self.make_client(
            single_factory,
            single_clock,
            FakeSleep(single_clock),
            timeout_seconds=1.0,
            max_retries=2,
            retry_backoff_seconds=0.0,
            call_budget_seconds=4.0,
        )
        single = await single_client.call_tool(
            "update_team_task", {"task_id": "t1"}, CONTEXT, replay_safe=False
        )
        assert single["error"]["code"] == "UPSTREAM_UNAVAILABLE"
        assert len(single_factory.calls) == 1

    async def test_client_error_status_is_not_retried(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        success = FakeResult(structured_content={"ok": True})
        factory = FakeClientFactory(
            clock,
            [
                ScriptedStep(0.0, error=FakeHttpStatusError(400)),
                ScriptedStep(0.0, result=success),
            ],
        )
        client = self.make_client(
            factory,
            clock,
            sleep,
            timeout_seconds=1.0,
            max_retries=2,
            retry_backoff_seconds=0.0,
            call_budget_seconds=4.0,
        )

        payload = await client.call_tool("search_compounds", {"query": "x"}, CONTEXT)

        assert payload["ok"] is False
        assert payload["error"]["code"] == "UPSTREAM_UNAVAILABLE"
        assert payload["error"]["retryable"] is False
        assert len(factory.calls) == 1


@dataclass
class FakeHttpResponse:
    status_code: int


class FakeHttpStatusError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.response = FakeHttpResponse(status_code)


class TestMcpToolReplaySafety:
    def make_client(
        self, factory: FakeClientFactory, clock: FakeClock, sleep: FakeSleep
    ) -> McpToolClient:
        server = McpServerConfig(
            name="collaboration",
            url="http://collaboration.local/mcp",
            scope="mcp:collaboration",
            timeout_seconds=1.0,
            max_retries=2,
            retry_backoff_seconds=0.0,
            call_budget_seconds=4.0,
        )
        return McpToolClient(server, SECRET, client_factory=factory, sleep=sleep, clock=clock)

    async def test_side_effecting_tool_without_idempotency_token_is_not_replayed(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        success = FakeResult(structured_content={"ok": True})
        factory = FakeClientFactory(
            clock,
            [
                ScriptedStep(0.5, error=TimeoutError()),
                ScriptedStep(0.0, result=success),
            ],
        )
        client = self.make_client(factory, clock, sleep)
        tool = McpTool(client, "update_team_task", side_effecting=True)

        payload = await tool.invoke(
            {"task_id": "t1", "expected_version": 1, "status": "completed"}, CONTEXT
        )

        assert payload["ok"] is False
        assert payload["error"]["code"] == "TIMEOUT"
        assert len(factory.calls) == 1

    async def test_side_effecting_tool_with_idempotency_token_is_replayed(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        success = FakeResult(structured_content={"ok": True})
        factory = FakeClientFactory(
            clock,
            [
                ScriptedStep(0.5, error=TimeoutError()),
                ScriptedStep(0.0, result=success),
            ],
        )
        client = self.make_client(factory, clock, sleep)
        tool = McpTool(client, "create_team_task", side_effecting=True)

        payload = await tool.invoke({"title": "t1", "assignee_actor_id": "main"}, CONTEXT)

        assert payload == {"ok": True}
        assert len(factory.calls) == 2
        expected_key = f"{CONTEXT.session_id}:{CONTEXT.tool_call_id}"
        assert factory.calls[1][1]["idempotency_key"] == expected_key

    async def test_read_only_tool_without_token_is_replayed(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        success = FakeResult(structured_content={"ok": True})
        factory = FakeClientFactory(
            clock,
            [
                ScriptedStep(0.5, error=TimeoutError()),
                ScriptedStep(0.0, result=success),
            ],
        )
        client = self.make_client(factory, clock, sleep)
        tool = McpTool(client, "list_team_tasks")

        payload = await tool.invoke({}, CONTEXT)

        assert payload == {"ok": True}
        assert len(factory.calls) == 2


class TestMcpCallBudgetConfiguration:
    def test_server_config_rejects_invalid_limits(self) -> None:
        valid = {
            "name": "compound",
            "url": "http://compound.local/mcp",
            "scope": "mcp:compound",
        }
        for overrides in (
            {"timeout_seconds": 0.0},
            {"timeout_seconds": float("inf")},
            {"max_retries": -1},
            {"max_retries": 11},
            {"retry_backoff_seconds": -0.1},
            {"call_budget_seconds": 0.0},
            {"timeout_seconds": 5.0, "call_budget_seconds": 4.0},
        ):
            with pytest.raises(McpCallBudgetConfigError):
                McpServerConfig(**valid, **overrides)

    def test_server_config_derives_worst_case_and_respects_explicit_budget(self) -> None:
        derived = McpServerConfig(
            name="compound",
            url="http://compound.local/mcp",
            scope="mcp:compound",
            timeout_seconds=3.0,
            max_retries=2,
            retry_backoff_seconds=1.0,
        )
        assert derived.worst_case_seconds == pytest.approx(12.0)
        assert derived.resolved_call_budget_seconds == pytest.approx(13.0)

        explicit = McpServerConfig(
            name="knowledge",
            url="http://knowledge.local/mcp",
            scope="mcp:knowledge",
            timeout_seconds=35.0,
            max_retries=2,
            retry_backoff_seconds=0.2,
            call_budget_seconds=40.0,
        )
        assert explicit.resolved_call_budget_seconds == 40.0
        assert explicit.minimum_attempt_seconds == 17.5

    def test_catalog_marks_mutating_tools_as_side_effecting(self) -> None:
        catalog = ToolCatalog.default()
        side_effecting = {
            "create_teammate",
            "create_team_task",
            "update_team_task",
            "send_team_message",
            "memory_write",
            "memory_forget",
            "publish_ranked_candidates",
            "validate_and_publish_formulation",
        }
        for name in side_effecting:
            definition = catalog.get(name)
            assert definition is not None, name
            assert definition.side_effecting is True, name
        for name in (
            "search_compounds",
            "search_knowledge",
            "list_team_tasks",
            "get_teammate",
            "memory_search",
            "memory_read",
            "memory_query",
        ):
            definition = catalog.get(name)
            assert definition is not None, name
            assert definition.side_effecting is False, name


class ConnectError(Exception):
    pass


class ReadTimeout(Exception):
    pass


class TestTransportFailureClassifier:
    def test_classifies_httpx_style_connect_and_timeout_exception_names(self) -> None:
        classifier = TransportFailureClassifier()
        assert classifier.classify(ConnectError("refused")) is FailureKind.CONNECTION
        assert classifier.classify(ReadTimeout("slow")) is FailureKind.TIMEOUT
        assert classifier.classify(FakeHttpStatusError(503)) is FailureKind.SERVER_ERROR
        assert classifier.classify(FakeHttpStatusError(404)) is FailureKind.REJECTED


class TestObservedResultShape:
    async def test_retry_success_keeps_envelope_schema_and_attempt_history(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        timeout_payload = {
            "ok": False,
            "error": {"code": "TIMEOUT", "message": "超时", "retryable": True, "details": {}},
        }
        success_payload = {"ok": True, "items": [], "total": 0}
        factory = FakeClientFactory(
            clock,
            [
                ScriptedStep(0.1, error=TimeoutError()),
                ScriptedStep(0.0, result=FakeResult(structured_content=success_payload)),
            ],
        )
        server = McpServerConfig(
            name="compound",
            url="http://compound.local/mcp",
            scope="mcp:compound",
            timeout_seconds=1.0,
            max_retries=2,
            retry_backoff_seconds=0.0,
            call_budget_seconds=4.0,
        )
        client = McpToolClient(
            server, SECRET, client_factory=factory, sleep=sleep, clock=clock
        )

        observed = await client.call_tool_observed(
            "search_compounds", {"query": "x"}, CONTEXT
        )

        assert observed.payload == success_payload
        assert [entry["attempt"] for entry in observed.attempts] == [1, 2]
        assert observed.attempts[0]["payload"]["ok"] is False
        assert set(observed.attempts[0]["payload"]["error"]) == {
            "code",
            "message",
            "retryable",
            "details",
        }
        assert observed.attempts[0]["payload"]["error"]["code"] == "TIMEOUT"
        assert observed.attempts[1]["payload"] == success_payload
        assert timeout_payload["error"]["code"] == "TIMEOUT"

    async def test_permanent_failure_keeps_existing_error_envelope(self) -> None:
        clock = FakeClock()
        sleep = FakeSleep(clock)
        factory = FakeClientFactory(
            clock,
            [ScriptedStep(0.3, error=ConnectionError("refused"))] * 4,
        )
        server = McpServerConfig(
            name="compound",
            url="http://compound.local/mcp",
            scope="mcp:compound",
            timeout_seconds=1.0,
            max_retries=2,
            retry_backoff_seconds=0.0,
            call_budget_seconds=4.0,
        )
        client = McpToolClient(
            server, SECRET, client_factory=factory, sleep=sleep, clock=clock
        )

        observed = await client.call_tool_observed(
            "search_compounds", {"query": "x"}, CONTEXT
        )

        assert observed.payload["ok"] is False
        assert set(observed.payload) == {"ok", "error"}
        assert set(observed.payload["error"]) == {"code", "message", "retryable", "details"}
        assert observed.payload["error"]["code"] == "UPSTREAM_UNAVAILABLE"
        assert observed.payload["error"]["retryable"] is True
        assert len(observed.attempts) == 3
