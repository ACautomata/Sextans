from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from adapter.db.archive.repository import DjangoRawArchiveRepository
from adapter.db.session.models import AuditLog as AuditLogRow
from adapter.db.session.models import RawArchiveRecord as RawArchiveRow
from adapter.db.session.models import Session as SessionRow
from adapter.db.session.models import ToolCall as ToolCallRow
from adapter.events.consumer import EventConsumer
from adapter.storage.archive import InMemoryRawObjectStore
from asgiref.sync import sync_to_async
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.archive.adapter import DjangoArchiveRecorder
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.review.model import ClassifierVerdict
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.sandbox.invoker import SandboxBashInvoker
from runtime.app.sandbox.model import CommandLimits, CommandResult
from runtime.app.sandbox.use_case import DraftSandboxService
from runtime.app.skills.activation import (
    BUILTIN_TOOL_NAMES,
    SkillActivationCommands,
)
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    ReviewDecision,
    RunState,
    RunStatus,
    RuntimeMessage,
    RuntimeRunRequest,
    SSEEvent,
    SSEEventType,
)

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


class UnusedRedisClient:
    """Placeholder so EventConsumer never opens a real Redis connection."""


class RecordingClassifier:
    def __init__(self) -> None:
        self.requests: list[Any] = []

    async def classify(self, request: Any, context: Any) -> ClassifierVerdict:
        self.requests.append(request)
        return ClassifierVerdict(ReviewDecision.ALLOW, "允许试跑")


class ScriptedSandboxProvider:
    """SandboxProvider double with programmable per-command behavior."""

    def __init__(self) -> None:
        self.exec_calls: list[tuple[str, str, CommandLimits]] = []

    async def exec(
        self, workspace_id: str, command: str, limits: CommandLimits
    ) -> CommandResult:
        self.exec_calls.append((workspace_id, command, limits))
        if "sleep" in command and not limits.run_in_background:
            return CommandResult(
                exit_code=None,
                signal=9,
                timed_out=True,
                stdout="partial-out",
                stderr="",
                stdout_sha256="1" * 64,
                stderr_sha256="2" * 64,
                duration_ms=limits.walltime_seconds * 1000,
                image_digest="sha256:" + "a" * 64,
                environment_lock_hash="b" * 64,
                runtime_version="microsandbox/0.8.7",
                limits=limits,
            )
        return CommandResult(
            exit_code=0,
            stdout="42\n",
            stderr="",
            stdout_sha256="3" * 64,
            stderr_sha256="4" * 64,
            duration_ms=15,
            image_digest="sha256:" + "a" * 64,
            environment_lock_hash="b" * 64,
            runtime_version="microsandbox/0.8.7",
            limits=limits,
            file_hashes={"out.txt": "5" * 64},
        )

    async def write_file(self, workspace_id: str, path: str, content: bytes) -> None:
        return None

    async def read_file(self, workspace_id: str, path: str) -> bytes:
        return b""

    async def destroy_workspace(self, workspace_id: str) -> None:
        return None


class RecordingEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))

    def of_type(self, event_type: SSEEventType) -> list[dict[str, Any]]:
        return [data for _sid, kind, data in self.events if kind == event_type]


class BashFlowBuilder:
    def request(
        self,
        session_id,
        tenant_id,
        user_id,
        *,
        active_skills: list[str] | None = None,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
        execution_id: str | None = None,
        allowed_tools: list[str] | None = None,
    ) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=session_id,
            tenant_id=tenant_id,
            user_id=user_id,
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(),
                seq=1,
                content=[{"type": "text", "text": "请用草稿试跑验证建模想法"}],
            ),
            request_id="req-draft-1",
            active_skills=active_skills or [],
            actor_kind=actor_kind,
            actor_id=actor_id,
            execution_id=execution_id,
            allowed_tools=allowed_tools,
        )

    def model(self, calls: list[tuple[str, dict[str, Any], str]]) -> ScriptedToolModel:
        turns = [
            AIMessage(
                content="",
                tool_calls=[
                    {"name": name, "args": args, "id": call_id},
                ],
            )
            for name, args, call_id in calls
        ]
        turns.append(AIMessage(content="草稿试跑结果已查看，仅供探索参考"))
        return ScriptedToolModel(turns=turns)

    def tool_catalog(self) -> ToolCatalog:
        return ToolCatalog.default()

    def assert_no_english_labels(self, text: str) -> None:
        for token in FORBIDDEN_LABEL_TOKENS:
            assert token not in text

    async def project_tool_events(
        self, writer: RecordingEventWriter, session_id
    ) -> None:
        consumer = EventConsumer(
            group="test-bash-flow", client=UnusedRedisClient()
        )
        tool_types = {
            SSEEventType.REVIEW_DECIDED,
            SSEEventType.TOOL_CALL_STARTED,
            SSEEventType.TOOL_CALL_COMPLETED,
            SSEEventType.SKILL_ACTIVATED,
        }
        for index, (sid, event_type, data) in enumerate(writer.events):
            if event_type not in tool_types:
                continue
            event = SSEEvent(
                id=f"evt-bash-{index}",
                type=event_type,
                session_id=sid,
                data=data,
                created_at=datetime(2026, 12, 29, tzinfo=UTC),
            )
            await sync_to_async(consumer.handle_event, thread_sensitive=True)(event)

    async def run_flow(
        self,
        calls: list[tuple[str, dict[str, Any], str]],
        provider: ScriptedSandboxProvider,
        *,
        active_skills: list[str] | None = None,
        with_db_session: bool = False,
        classifier: RecordingClassifier | None = None,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
        execution_id: str | None = None,
        allowed_tools: list[str] | None = None,
    ):
        session_id = uuid4()
        tenant_id = uuid4()
        user_id = uuid4()
        now = datetime.now(UTC)
        if with_db_session:
            await sync_to_async(SessionRow.objects.using("session").create)(
                id=session_id,
                tenant_id=tenant_id,
                user_id=user_id,
                kind="research_task",
                status="active",
                title="草稿试跑会话",
                created_at=now,
                updated_at=now,
            )
        objects = InMemoryRawObjectStore()
        repository = DjangoRawArchiveRepository(objects=objects)
        archive = DjangoArchiveRecorder(repository)
        writer = RecordingEventWriter()
        skills = SkillRegistry.default()
        catalog = self.tool_catalog()
        rules = DeterministicReviewRules.default(skills, catalog)
        policy = ReviewPolicy(rules, classifier)
        invoker = SandboxBashInvoker(DraftSandboxService(provider))
        graph = ReActGraph(
            self.model(calls),
            tools={"Bash": invoker},
            checkpointer=InMemorySaver(),
            policy=policy,
            skills=skills,
            catalog=catalog,
            events=writer,
            archive=archive,
        ).compile()
        orchestrator = RunOrchestrator(
            graph, writer, archive=archive, skills=skills
        )
        request = self.request(
            session_id,
            tenant_id,
            user_id,
            active_skills=active_skills,
            actor_kind=actor_kind,
            actor_id=actor_id,
            execution_id=execution_id,
            allowed_tools=allowed_tools,
        )
        run_id = f"run-{uuid4().hex[:8]}"
        await orchestrator.run(request, run_id)
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": execution_id or str(session_id)}}
        )
        records = await asyncio.to_thread(
            repository.list_for_session, tenant_id, session_id
        )
        if with_db_session:
            await self.project_tool_events(writer, session_id)
        return session_id, tenant_id, writer, snapshot, records, graph

    def rows_for(self, session_id) -> list[ToolCallRow]:
        return list(
            ToolCallRow.objects.using("session").filter(session_id=session_id)
        )


@pytest.mark.django_db(databases=["default", "session"], transaction=True)
class TestBashReviewAndAuditFlow:
    async def test_bash_is_not_builtin_exempt_and_persists_everywhere(self) -> None:
        builder = BashFlowBuilder()
        skills = SkillRegistry.default()
        commands = SkillActivationCommands(skills)
        assert "Bash" not in BUILTIN_TOOL_NAMES
        assert not commands.handles("Bash")
        assert "Bash" not in skills.tools_for(["numerical_modeling"]) - {"Bash"}

        provider = ScriptedSandboxProvider()
        command = "python -c 'import numpy as np; print(np.arange(6).sum())'"
        classifier = RecordingClassifier()
        session_id, tenant_id, writer, snapshot, records, _graph = (
            await builder.run_flow(
                [
                    (
                        "activate_skill",
                        {"skill_id": "numerical_modeling"},
                        "call-skill",
                    ),
                    ("Bash", {"command": command, "timeout": 30}, "call-bash"),
                ],
                provider,
                with_db_session=True,
                classifier=classifier,
            )
        )

        assert len(provider.exec_calls) == 1
        reviews = writer.of_type(SSEEventType.REVIEW_DECIDED)
        bash_reviews = [r for r in reviews if r["tool_name"] == "Bash"]
        assert len(bash_reviews) == 1
        assert bash_reviews[0]["decision"] == "allow"
        assert bash_reviews[0]["rule"] != "builtin_tool"
        assert bash_reviews[0]["rule"] == "classifier"
        assert bash_reviews[0]["mcp_server"] == "sandbox-bash"
        assert len(classifier.requests) == 1

        started = [
            s
            for s in writer.of_type(SSEEventType.TOOL_CALL_STARTED)
            if s["tool_name"] == "Bash"
        ]
        assert len(started) == 1
        assert started[0]["mcp_server"] == "sandbox-bash"
        assert started[0]["input"] == {"command": command, "timeout": 30}
        assert started[0]["review_result"] == "allow"

        completed = [
            c
            for c in writer.of_type(SSEEventType.TOOL_CALL_COMPLETED)
            if c["tool_name"] == "Bash"
        ]
        assert len(completed) == 1
        output = completed[0]["output"]
        assert completed[0]["status"] == "success"
        assert completed[0]["review_result"] == "allow"
        assert output["ok"] is True
        assert output["kind"] == "draft_smoke"
        assert output["exploratory"] is True
        assert "pending" not in output
        assert output["stdout"] == "42\n"
        builder.assert_no_english_labels(str(output["summary"]))
        builder.assert_no_english_labels(str(output["message"]))

        bash_archive = [
            r
            for r in records
            if r.kind.startswith("tool.") and r.payload.get("tool_name") == "Bash"
        ]
        review_records = [
            r
            for r in records
            if r.kind == "review.decided"
            and r.payload.get("tool_name") == "Bash"
        ]
        assert len(review_records) == 1
        assert review_records[0].payload["code"] is None
        call_records = [
            r
            for r in records
            if r.kind == "tool.call" and r.payload.get("tool_name") == "Bash"
        ]
        assert len(call_records) == 1
        assert call_records[0].payload["input"]["command"] == command
        result_records = [
            r
            for r in records
            if r.kind == "tool.result" and r.payload.get("tool_name") == "Bash"
        ]
        assert len(result_records) == 1
        assert result_records[0].payload["input"]["command"] == command
        archived_output = result_records[0].payload["output"]
        assert archived_output == output
        assert archived_output["stdout_sha256"] == "3" * 64
        assert result_records[0].payload["deterministic_evidence"] is None
        assert len(bash_archive) >= 2

        complete_rows = await sync_to_async(
            lambda: list(
                RawArchiveRow.objects.using("session").filter(
                    session_id=session_id, complete=True, integrity="complete"
                )
            )
        )()
        assert {row.kind for row in complete_rows} >= {
            "review.decided",
            "tool.call",
            "tool.result",
        }

        rows = await sync_to_async(builder.rows_for)(session_id)
        bash_rows = [row for row in rows if row.tool_name == "Bash"]
        assert len(bash_rows) == 1
        row = bash_rows[0]
        assert row.mcp_server == "sandbox-bash"
        assert row.review_result == "allow"
        assert row.status == "success"
        assert row.input == {"command": command, "timeout": 30}
        assert row.output["exploratory"] is True
        assert row.output["kind"] == "draft_smoke"
        assert "pending" not in row.output
        assert row.output["stdout_sha256"] == "3" * 64

        audit_rows = await sync_to_async(
            lambda: list(
                AuditLogRow.objects.using("session").filter(
                    detail__tool_call_id="call-bash"
                )
            )
        )()
        assert len(audit_rows) >= 2
        assert not snapshot.interrupts

    async def test_forbidden_command_denied_with_zero_sandbox_exec(self) -> None:
        builder = BashFlowBuilder()
        provider = ScriptedSandboxProvider()
        classifier = RecordingClassifier()
        bad_command = "cat /var/run/docker.sock"
        session_id, tenant_id, writer, snapshot, records, _graph = (
            await builder.run_flow(
                [("Bash", {"command": bad_command}, "call-deny")],
                provider,
                active_skills=["numerical_modeling"],
                with_db_session=True,
                classifier=classifier,
            )
        )

        assert provider.exec_calls == []
        assert classifier.requests == []
        reviews = writer.of_type(SSEEventType.REVIEW_DECIDED)
        assert len(reviews) == 1
        decision = reviews[0]
        assert decision["decision"] == "deny"
        assert decision["rule"] == "bash_command_policy"
        assert decision["tool_name"] == "Bash"
        assert decision["mcp_server"] == "sandbox-bash"
        builder.assert_no_english_labels(str(decision["reason"]))
        assert writer.of_type(SSEEventType.TOOL_CALL_STARTED) == []
        assert writer.of_type(SSEEventType.TOOL_CALL_COMPLETED) == []

        review_records = [
            r
            for r in records
            if r.kind == "review.decided" and r.payload.get("tool_name") == "Bash"
        ]
        assert len(review_records) == 1
        assert review_records[0].payload["code"] == "BASH_COMMAND_FORBIDDEN"
        result_records = [
            r
            for r in records
            if r.kind == "tool.result" and r.payload.get("tool_name") == "Bash"
        ]
        assert len(result_records) == 1
        assert result_records[0].payload["status"] == "denied"

        tool_messages = [
            m
            for m in snapshot.values["messages"]
            if isinstance(m, ToolMessage) and m.name == "Bash"
        ]
        assert len(tool_messages) == 1
        payload = json.loads(tool_messages[0].content)
        assert payload["ok"] is False
        assert payload["review_result"] == "deny"
        assert payload["error"]["details"]["rule"] == "bash_command_policy"
        builder.assert_no_english_labels(payload["reason"])

        rows = await sync_to_async(builder.rows_for)(session_id)
        assert len(rows) == 1
        row = rows[0]
        assert row.tool_name == "Bash"
        assert row.mcp_server == "sandbox-bash"
        assert row.review_result == "deny"
        assert row.status == "error"
        assert row.input == {"command": bad_command}
        builder.assert_no_english_labels(str(row.review_reason))


@pytest.mark.django_db(databases=["default", "session"], transaction=True)
class TestBashCapabilityAndNonWakeup:
    async def test_bash_without_active_skill_is_denied_by_whitelist(self) -> None:
        builder = BashFlowBuilder()
        provider = ScriptedSandboxProvider()
        session_id, _tenant_id, writer, _snapshot, _records, _graph = (
            await builder.run_flow(
                [("Bash", {"command": "python -c 'print(1)'"}, "call-no-skill")],
                provider,
                active_skills=[],
                with_db_session=True,
            )
        )
        assert provider.exec_calls == []
        review = writer.of_type(SSEEventType.REVIEW_DECIDED)[0]
        assert review["decision"] == "deny"
        assert review["rule"] == "capability_whitelist"
        rows = await sync_to_async(builder.rows_for)(session_id)
        assert len(rows) == 1
        assert rows[0].review_result == "deny"
        assert rows[0].status == "error"

    async def test_timeout_and_background_never_wait_or_wake(self) -> None:
        builder = BashFlowBuilder()
        provider = ScriptedSandboxProvider()
        session_id, _tenant_id, writer, snapshot, _records, graph = (
            await builder.run_flow(
                [
                    ("Bash", {"command": "sleep 999", "timeout": 1}, "call-fg"),
                    (
                        "Bash",
                        {"command": "python fit.py", "run_in_background": True},
                        "call-bg",
                    ),
                ],
                provider,
                active_skills=["numerical_modeling"],
            )
        )
        completed = writer.of_type(SSEEventType.TOOL_CALL_COMPLETED)
        assert len(completed) == 2
        fg, bg = completed
        assert fg["status"] == "success"
        assert fg["output"]["timed_out"] is True
        assert fg["output"]["exit_code"] is None
        assert fg["output"]["stdout"] == "partial-out"
        assert "pending" not in fg["output"]

        assert bg["status"] == "success"
        assert bg["output"]["background"] is True
        assert isinstance(bg["output"]["log_path"], str)
        assert bg["output"]["log_path"].startswith("logs/")
        assert "pending" not in bg["output"]

        assert snapshot.values.get("pending_waits") in ([], None)
        assert writer.of_type(SSEEventType.OPERATION_STARTED) == []
        assert writer.of_type(SSEEventType.OPERATION_WAITING) == []
        assert writer.of_type(SSEEventType.OPERATION_COMPLETED) == []
        assert not snapshot.interrupts
        for event_type, data in [
            (kind, payload) for _sid, kind, payload in writer.events
        ]:
            if event_type == SSEEventType.SESSION_STATUS:
                assert data.get("run_state") != RunState.WAITING.value
            if event_type == SSEEventType.RUN_COMPLETED:
                assert data.get("status") == RunStatus.COMPLETED.value
        run_completed = writer.of_type(SSEEventType.RUN_COMPLETED)
        assert run_completed and all(
            item.get("status") == RunStatus.COMPLETED.value for item in run_completed
        )
        assert graph is not None

    async def test_collaborator_bash_uses_actor_and_execution_scope(self) -> None:
        builder = BashFlowBuilder()
        provider = ScriptedSandboxProvider()
        teammate_id = str(uuid4())
        _s1, _t1, _w1, _snap1, _r1, _g1 = await builder.run_flow(
            [("Bash", {"command": "echo one"}, "call-a")],
            provider,
            active_skills=["numerical_modeling"],
            actor_kind="teammate",
            actor_id=teammate_id,
            execution_id="exec-1",
            allowed_tools=["Bash"],
        )
        _s2, _t2, _w2, _snap2, _r2, _g2 = await builder.run_flow(
            [("Bash", {"command": "echo two"}, "call-b")],
            provider,
            active_skills=["numerical_modeling"],
            actor_kind="teammate",
            actor_id=teammate_id,
            execution_id="exec-2",
            allowed_tools=["Bash"],
        )
        assert len(provider.exec_calls) == 2
        assert provider.exec_calls[0][0] != provider.exec_calls[1][0]
