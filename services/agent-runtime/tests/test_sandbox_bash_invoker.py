from __future__ import annotations

import asyncio
from typing import Any

import pytest
from runtime.app.artifacts import ArtifactPublisher
from runtime.app.declarations import ToolResultReader
from runtime.app.execution.tool_calls import ToolCallRunner
from runtime.app.sandbox.invoker import SandboxBashInvoker
from runtime.app.sandbox.model import (
    DEFAULT_TIMEOUT_SECONDS,
    DRAFT_KIND,
    CommandLimits,
    CommandResult,
)
from runtime.app.sandbox.use_case import DraftSandboxService
from runtime.app.tools import TimedToolInvoker, ToolContext, ToolInvoker
from sextans.contracts import ToolCallStatus

FORBIDDEN_LABEL_TOKENS = (
    "MCP",
    "numerics",
    "planning",
    "sandbox-bash",
    "solve_model",
    "Bash",
    "Agent",
    "Skill",
    "LLM",
    "ToolCall",
    "HITL",
)


class BashUserTextPolicy:
    def __init__(self) -> None:
        self._tokens = FORBIDDEN_LABEL_TOKENS

    def assert_clean(self, text: str) -> None:
        for token in self._tokens:
            assert token not in text

    def tool_context(self, **overrides: Any) -> ToolContext:
        base: dict[str, Any] = {
            "tenant_id": "tenant-1",
            "user_id": "user-1",
            "session_id": "session-1",
            "request_id": "req-1",
            "tool_call_id": "call-1",
        }
        base.update(overrides)
        return ToolContext(**base)


class StubSandboxProvider:
    """SandboxProvider double returning scripted results and recording calls."""

    def __init__(
        self,
        results: list[CommandResult] | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        self.exec_calls: list[tuple[str, str, CommandLimits]] = []
        self.destroy_calls: list[str] = []
        self._results = list(results or [])
        self._delay_seconds = delay_seconds

    def _next_result(self, limits: CommandLimits) -> CommandResult:
        if self._results:
            return self._results.pop(0)
        return CommandResult(
            exit_code=0,
            stdout="ok\n",
            stderr="",
            stdout_sha256="a" * 64,
            stderr_sha256="b" * 64,
            duration_ms=12,
            image_digest="sha256:" + "c" * 64,
            environment_lock_hash="d" * 64,
            runtime_version="microsandbox/0.8.7",
            limits=limits,
            file_hashes={"draft.py": "e" * 64},
        )

    async def exec(
        self, workspace_id: str, command: str, limits: CommandLimits
    ) -> CommandResult:
        self.exec_calls.append((workspace_id, command, limits))
        if self._delay_seconds:
            await asyncio.sleep(self._delay_seconds)
        return self._next_result(limits)

    async def write_file(self, workspace_id: str, path: str, content: bytes) -> None:
        return None

    async def read_file(self, workspace_id: str, path: str) -> bytes:
        return b""

    async def destroy_workspace(self, workspace_id: str) -> None:
        self.destroy_calls.append(workspace_id)


class RecordingInvoker:
    def __init__(self) -> None:
        self.contexts: list[ToolContext] = []

    @property
    def timeout_seconds(self) -> float:
        return 126.0

    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        self.contexts.append(context)
        return {"ok": True}


class TestSandboxBashInvokerContract:
    @pytest.fixture
    def text_policy(self) -> BashUserTextPolicy:
        return BashUserTextPolicy()

    def test_declares_timed_invoker_budget_126_seconds(self) -> None:
        service = DraftSandboxService(StubSandboxProvider())
        invoker = SandboxBashInvoker(service)
        assert isinstance(invoker, ToolInvoker)
        assert isinstance(invoker, TimedToolInvoker)
        assert invoker.timeout_seconds == 126.0

    async def test_foreground_success_returns_bare_draft_business_dict(
        self, text_policy: BashUserTextPolicy
    ) -> None:
        provider = StubSandboxProvider()
        service = DraftSandboxService(provider)
        invoker = SandboxBashInvoker(service)
        result = await invoker.invoke(
            {"command": "python -c 'print(1)'"}, text_policy.tool_context()
        )

        assert result["ok"] is True
        assert result["kind"] == DRAFT_KIND
        assert result["exploratory"] is True
        assert result["background"] is False
        assert result["timed_out"] is False
        assert result["exit_code"] == 0
        assert "pending" not in result
        assert "schema_version" not in result
        assert ToolResultReader.read(result) is None
        text_policy.assert_clean(str(result["summary"]))
        text_policy.assert_clean(str(result["message"]))
        assert len(provider.exec_calls) == 1
        limits = provider.exec_calls[0][2]
        assert limits.walltime_seconds == DEFAULT_TIMEOUT_SECONDS
        assert limits.run_in_background is False

    async def test_scope_uses_main_isolation_and_collaborator_execution_scope(
        self, text_policy: BashUserTextPolicy
    ) -> None:
        provider = StubSandboxProvider()
        invoker = SandboxBashInvoker(DraftSandboxService(provider))

        await invoker.invoke({"command": "echo main"}, text_policy.tool_context())
        await invoker.invoke(
            {"command": "echo teammate"},
            text_policy.tool_context(
                actor_kind="teammate",
                actor_id="tm-alpha",
                teammate_id="tm-alpha",
                execution_id="teammate:tm-alpha",
            ),
        )
        await invoker.invoke(
            {"command": "echo other-exec"},
            text_policy.tool_context(
                actor_kind="teammate",
                actor_id="tm-alpha",
                teammate_id="tm-alpha",
                execution_id="teammate:tm-alpha:attempt-2",
            ),
        )
        ids = [call[0] for call in provider.exec_calls]
        assert len(set(ids)) == 3
        assert ids[0] != ids[1]


class TestSandboxBashInvokerResultsAndValidation:
    @pytest.fixture
    def text_policy(self) -> BashUserTextPolicy:
        return BashUserTextPolicy()

    async def test_non_zero_exit_and_timeout_are_inline_ok_true_results(self) -> None:
        provider = StubSandboxProvider(
            results=[
                CommandResult(
                    exit_code=2,
                    stdout="partial",
                    stderr="Traceback",
                    stdout_sha256="a" * 64,
                    stderr_sha256="b" * 64,
                    duration_ms=30,
                    image_digest="img",
                    environment_lock_hash="lock",
                    runtime_version="rt",
                ),
                CommandResult(
                    exit_code=None,
                    signal=9,
                    timed_out=True,
                    stdout="before kill",
                    stderr="",
                    stdout_sha256="a" * 64,
                    stderr_sha256="b" * 64,
                    duration_ms=60000,
                    image_digest="img",
                    environment_lock_hash="lock",
                    runtime_version="rt",
                ),
            ]
        )
        invoker = SandboxBashInvoker(DraftSandboxService(provider))
        runner = ToolCallRunner(
            {"Bash": invoker}, ArtifactPublisher(), tool_timeout_seconds=0.05
        )
        state = {"tenant_id": "tenant-1", "session_id": "session-1"}
        decision = {
            "tool_name": "Bash",
            "tool_call_id": "call-1",
            "args": {"command": "exit 2"},
        }
        failed_exit = await runner.run(state, decision)
        assert failed_exit.status == ToolCallStatus.SUCCESS
        assert failed_exit.payload["ok"] is True
        assert failed_exit.payload["exit_code"] == 2
        assert failed_exit.payload["timed_out"] is False
        assert "pending" not in failed_exit.payload

        timed_out = await runner.run(
            state,
            {**decision, "tool_call_id": "call-2", "args": {"command": "sleep 999"}},
        )
        assert timed_out.status == ToolCallStatus.SUCCESS
        assert timed_out.payload["ok"] is True
        assert timed_out.payload["timed_out"] is True
        assert timed_out.payload["stdout"] == "before kill"
        assert timed_out.error is None
        assert "pending" not in timed_out.payload

    async def test_invalid_arguments_rejected_in_chinese_without_exec(
        self, text_policy: BashUserTextPolicy
    ) -> None:
        provider = StubSandboxProvider()
        invoker = SandboxBashInvoker(DraftSandboxService(provider))
        bad_payloads: list[dict[str, Any]] = [
            {"command": ""},
            {"command": "   "},
            {"command": "x" * 20_001},
            {"command": "ls", "timeout": 0},
            {"command": "ls", "timeout": 121},
            {"command": "ls", "timeout": True},
            {"command": "ls", "run_in_background": "yes"},
            {"command": "ls", "workspace_id": "ws-attacker"},
            {"command": "ls", "tenant_id": "other-tenant"},
        ]
        for payload in bad_payloads:
            result = await invoker.invoke(payload, text_policy.tool_context())
            assert result["ok"] is False
            error = result["error"]
            assert error["code"] == "INVALID_INPUT"
            text_policy.assert_clean(str(error["message"]))
            assert "pending" not in result
        assert provider.exec_calls == []


class TestToolRunnerSandboxTimeoutAndScope:
    async def test_runner_honors_invoker_timeout_over_default_budget(self) -> None:
        provider = StubSandboxProvider(delay_seconds=0.2)
        invoker = SandboxBashInvoker(DraftSandboxService(provider))
        runner = ToolCallRunner(
            {"Bash": invoker}, ArtifactPublisher(), tool_timeout_seconds=0.03
        )
        assert runner.timeout_for(invoker) == 126.0
        execution = await runner.run(
            {"tenant_id": "t", "session_id": "s"},
            {
                "tool_name": "Bash",
                "tool_call_id": "call-slow",
                "args": {"command": "sleep 0.2"},
            },
        )
        assert execution.status == ToolCallStatus.SUCCESS
        assert execution.payload["ok"] is True

    async def test_runner_passes_execution_id_into_tool_context(self) -> None:
        invoker = RecordingInvoker()
        runner = ToolCallRunner(
            {"Bash": invoker}, ArtifactPublisher(), tool_timeout_seconds=1.0
        )
        state = {
            "tenant_id": "t1",
            "session_id": "s1",
            "request_id": "r1",
            "actor_kind": "teammate",
            "actor_id": "tm-1",
            "execution_id": "teammate:tm-1",
        }
        result = await runner.run(
            state,
            {
                "tool_name": "Bash",
                "tool_call_id": "tc-1",
                "args": {"command": "echo hi"},
            },
        )
        assert result.status == ToolCallStatus.SUCCESS
        assert len(invoker.contexts) == 1
        assert invoker.contexts[0].execution_id == "teammate:tm-1"
