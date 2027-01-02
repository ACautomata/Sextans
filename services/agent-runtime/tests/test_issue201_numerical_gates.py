from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.archive.memory import InMemoryArchiveRecorder
from runtime.app.archive.repository import ArchiveRecorder
from runtime.app.execution.stack import ExecutionStack
from runtime.app.gate.idempotency import InMemoryIdempotencyStore
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.review.model import (
    ClassifierVerdict,
    ReviewContext,
    ReviewRequest,
)
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import (
    BashCommandPolicyRule,
    CallRateRule,
    DeterministicReviewRules,
)
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillDefinition, SkillRegistry
from sextans.contracts import (
    InterruptAction,
    InterruptResponse,
    ReviewDecision,
    ReviewMode,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEventType,
)

FORBIDDEN_TOKENS = (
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


class GateFixtures:
    """Real tool catalog and skill registry including report submission."""

    def catalog(self) -> ToolCatalog:
        return ToolCatalog.default()

    def skills(self) -> SkillRegistry:
        return SkillRegistry(
            [
                SkillDefinition(
                    id="numerical_modeling",
                    name="数值建模与实验规划",
                    description="数值建模与实验规划",
                    instructions="",
                    bound_tools=(
                        "Bash",
                        "solve_model",
                        "get_run_result",
                        "submit_experiment_planning_report",
                        "search_experiment_planning_reports",
                    ),
                )
            ]
        )

    def context(self, **overrides: Any) -> ReviewContext:
        values: dict[str, Any] = {
            "tenant_id": "tenant-1",
            "user_id": "user-1",
            "session_id": "session-1",
            "active_skills": ("numerical_modeling",),
            "now": datetime(2026, 12, 29, tzinfo=UTC),
        }
        values.update(overrides)
        return ReviewContext(**values)

    def report_args(self, **overrides: Any) -> dict[str, Any]:
        report: dict[str, Any] = {
            "goal": "优化吸附自由能",
            "model_rationale": "基于已求解模型",
            "quoted_metrics": [
                {
                    "name": "能量",
                    "metric_key": "e",
                    "value": 1.0,
                    "unit": "eV",
                }
            ],
        }
        report.update(overrides)
        return {"report": report}


class SpyClassifier:
    def __init__(self) -> None:
        self.calls: list[ReviewRequest] = []

    async def classify(self, request: ReviewRequest, context: ReviewContext) -> ClassifierVerdict:
        self.calls.append(request)
        return ClassifierVerdict(ReviewDecision.ALLOW, "符合当前任务范围")


class TestPlanningSubmissionDeVerification:
    def test_review_context_defaults_and_rule_chain_order(self) -> None:
        fixtures = GateFixtures()
        context = fixtures.context()
        assert context.batch_tool_calls == ()
        for field in (
            "confirmed_solve_runs",
            "solve_records_loaded",
            "team_tasks",
            "team_tasks_loaded",
            "verified_planning_report_ids",
        ):
            assert field not in ReviewContext.__dataclass_fields__
        assert "in_flight_solve_tool_call_ids" not in ReviewContext.__dataclass_fields__

        rules = DeterministicReviewRules.default(fixtures.skills(), fixtures.catalog())
        names = [type(rule).__name__ for rule in rules._rules]
        assert "NumericalPlanReferenceRule" not in names
        assert "NumericalTeamTaskCompletionRule" not in names
        assert names.index("BashCommandPolicyRule") < names.index("CallRateRule")
        assert isinstance(rules._rules[names.index("BashCommandPolicyRule")], BashCommandPolicyRule)
        assert isinstance(rules._rules[names.index("CallRateRule")], CallRateRule)

    async def test_submit_without_solve_records_reaches_publication_gate(self) -> None:
        fixtures = GateFixtures()
        catalog = fixtures.catalog()
        classifier = SpyClassifier()
        policy = ReviewPolicy(
            DeterministicReviewRules.default(fixtures.skills(), catalog),
            classifier,
        )
        context = fixtures.context(
            batch_tool_calls=(
                {
                    "tool_call_id": "tc-sub",
                    "tool_name": "submit_experiment_planning_report",
                    "args": fixtures.report_args(),
                },
            ),
        )
        outcome = await policy.review(
            ReviewRequest("tc-sub", "submit_experiment_planning_report", fixtures.report_args()),
            context,
        )
        assert outcome.decision == ReviewDecision.ESCALATE
        assert outcome.rule == "consequential_publication"
        assert outcome.code == "PUBLICATION_CONFIRMATION_REQUIRED"
        assert "自动核验" not in outcome.reason
        assert len(classifier.calls) == 0

    async def test_parallel_submit_is_not_denied_by_rule_chain(self) -> None:
        fixtures = GateFixtures()
        catalog = fixtures.catalog()
        rules = DeterministicReviewRules.default(fixtures.skills(), catalog)
        context = fixtures.context(
            batch_tool_calls=(
                {"tool_call_id": "tc-solve", "tool_name": "solve_model", "args": {}},
                {
                    "tool_call_id": "tc-sub",
                    "tool_name": "submit_experiment_planning_report",
                    "args": {},
                },
            ),
        )
        evaluation = rules.evaluate(
            ReviewRequest(
                "tc-sub",
                "submit_experiment_planning_report",
                fixtures.report_args(),
            ),
            context,
        )
        assert evaluation.allowed

    def test_removed_validate_tool_absent_from_catalog_and_schema(self) -> None:
        catalog = ToolCatalog.default()
        assert catalog.get("validate_experiment_planning_report") is None
        assert catalog.get("get_validation_report") is None
        submit = catalog.get("submit_experiment_planning_report")
        assert submit is not None
        report_schema = submit.args_schema["properties"]["report"]
        assert set(report_schema["required"]) == {"goal", "model_rationale", "quoted_metrics"}
        assert "run_refs" not in report_schema["properties"]
        metric_props = report_schema["properties"]["quoted_metrics"]["items"]["properties"]
        assert set(metric_props) == {"name", "metric_key", "value", "unit"}


class TestCreateTeamTaskCatalogWithoutNumericalFlag:
    async def test_create_schema_has_no_flag_and_rejects_it(self) -> None:
        catalog = ToolCatalog.default()
        create_def = catalog.get("create_team_task")
        update_def = catalog.get("update_team_task")
        assert create_def is not None and update_def is not None
        props = create_def.args_schema["properties"]
        assert "requires_numerical" not in props
        assert "requires_numerical" not in create_def.args_schema.get("required", [])
        assert "requires_numerical" not in create_def.description
        assert "requires_numerical" not in update_def.args_schema["properties"]

        fixtures = GateFixtures()
        rules = DeterministicReviewRules.default(fixtures.skills(), catalog)
        policy = ReviewPolicy(rules, None)
        context = fixtures.context()
        allowed = await policy.review(
            ReviewRequest(
                "tc-c",
                "create_team_task",
                {"title": "求解吸附自由能", "assignee_actor_id": "main"},
            ),
            context,
        )
        assert allowed.decision == ReviewDecision.ALLOW
        for tool, base_args in (
            (
                "create_team_task",
                {"title": "求解吸附自由能", "assignee_actor_id": "main"},
            ),
            (
                "update_team_task",
                {"task_id": "t1", "expected_version": 1, "status": "executing"},
            ),
        ):
            denied = await policy.review(
                ReviewRequest(
                    f"tc-{tool}",
                    tool,
                    {**base_args, "requires_numerical": True},
                ),
                context,
            )
            assert denied.decision == ReviewDecision.DENY
            assert denied.rule == "argument_schema"


class GateSpyInvoker:
    def __init__(self, name: str, payload: dict[str, Any] | None = None) -> None:
        self.name = name
        self.calls: list[dict[str, Any]] = []
        self._payload = payload or {"ok": True}

    async def invoke(self, args: dict[str, Any], context: Any) -> dict[str, Any]:
        self.calls.append(dict(args))
        return dict(self._payload)


class GateEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id: Any, event_type: SSEEventType, data: dict[str, Any]) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))

    def of_type(self, event_type: SSEEventType) -> list[dict[str, Any]]:
        return [data for _sid, kind, data in self.events if kind == event_type]


@dataclass(frozen=True)
class GraphRunResult:
    graph: Any
    snapshot: Any
    writer: GateEventWriter
    spies: dict[str, GateSpyInvoker]
    classifier: SpyClassifier
    request: RuntimeRunRequest
    orchestrator: RunOrchestrator
    session_id: Any
    review_audits: tuple[dict[str, Any], ...] = ()
    archive: Any = None

    def tool_payloads(self) -> list[dict[str, Any]]:
        messages = self.snapshot.values.get("messages", [])
        return [json.loads(m.content) for m in messages if getattr(m, "type", "") == "tool"]

    def reviews_for(self, tool_name: str) -> list[dict[str, Any]]:
        return [item for item in self.review_audits if item["tool_name"] == tool_name]


class ReviewGraphSessionRunner:
    last_execution: ExecutionStack | None = None

    def build(self, batches: list[list[dict[str, Any]]] | None, **kwargs: Any) -> Any:
        fixtures = GateFixtures()
        skills = fixtures.skills()
        catalog = fixtures.catalog()
        turns = [AIMessage(content="", tool_calls=batch) for batch in (batches or [])]
        if not batches or kwargs.get("append_final_text", True):
            turns.append(AIMessage(content="本轮说明已完成"))
        model = ScriptedToolModel(turns=turns)
        classifier = kwargs.get("classifier") or SpyClassifier()
        policy = kwargs.get("policy") or ReviewPolicy(
            DeterministicReviewRules.default(skills, catalog), classifier
        )
        writer = GateEventWriter()
        archive: ArchiveRecorder = kwargs.get("archive") or InMemoryArchiveRecorder()
        tool_names = (
            "Bash",
            "solve_model",
            "get_run_result",
            "submit_experiment_planning_report",
            "search_experiment_planning_reports",
            "update_team_task",
            "create_team_task",
        )
        spies = kwargs.get("spies") or {
            name: GateSpyInvoker(
                name,
                {"ok": True, "exploratory": True, "kind": "draft_smoke"}
                if name == "Bash"
                else {"ok": True},
            )
            for name in tool_names
        }
        execution = ExecutionStack(
            llm=model,
            tools=spies,
            skills=skills,
            catalog=catalog,
            policy=policy,
            events=writer,
            operations=None,
            archive=archive,
            declarations=None,
        )
        self.last_execution = execution
        graph = ReActGraph(
            model,
            checkpointer=InMemorySaver(),
            execution=execution,
            archive=archive,
        ).compile()
        orchestrator = RunOrchestrator(
            graph,
            writer,
            idempotency=InMemoryIdempotencyStore(),
            skills=skills,
            archive=archive,
        )
        session_id = kwargs.get("session_id") or uuid4()
        request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=kwargs.get("tenant_id") or uuid4(),
            user_id=kwargs.get("user_id") or uuid4(),
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(),
                seq=1,
                content=[{"type": "text", "text": "请进行数值建模与规划"}],
            ),
            request_id=f"req-{uuid4().hex[:8]}",
            review_mode=kwargs.get("review_mode", ReviewMode.AUTO),
            active_skills=["numerical_modeling"],
        )
        return (
            graph,
            orchestrator,
            request,
            writer,
            spies,
            classifier,
            archive,
        )

    async def run(
        self, batches: list[list[dict[str, Any]]] | None, **kwargs: Any
    ) -> GraphRunResult:
        (
            graph,
            orchestrator,
            request,
            writer,
            spies,
            classifier,
            archive,
        ) = self.build(batches, **kwargs)
        run_id = kwargs.get("run_id") or f"run-{uuid4().hex[:8]}"
        await orchestrator.run(request, run_id)
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        if hasattr(archive, "list_records"):
            records = await archive.list_records(request.session_id)
            review_audits = tuple(r.payload for r in records if r.kind == "review.decided")
        else:
            review_audits = tuple(writer.of_type(SSEEventType.REVIEW_DECIDED))
        return GraphRunResult(
            graph=graph,
            snapshot=snapshot,
            writer=writer,
            spies=spies,
            classifier=classifier,
            request=request,
            orchestrator=orchestrator,
            session_id=request.session_id,
            review_audits=review_audits,
            archive=archive,
        )

    async def resume(
        self,
        prev: GraphRunResult,
        action: InterruptAction,
        *,
        args: dict[str, Any] | None = None,
        edits: dict[str, dict[str, Any]] | None = None,
    ) -> GraphRunResult:
        before_audits = len(prev.review_audits)
        if hasattr(prev.archive, "list_records"):
            before_audits = len(await prev.archive.list_records(prev.session_id))
        interrupt_id = prev.writer.of_type(SSEEventType.INTERRUPT_REQUESTED)[-1]["interrupt_id"]
        resume = RuntimeResumeRequest(
            session_id=prev.session_id,
            tenant_id=prev.request.tenant_id,
            user_id=prev.request.user_id,
            interrupt_id=interrupt_id,
            idempotency_key=f"idem-{uuid4().hex[:8]}",
            response=InterruptResponse(action=action, args=args, edits=edits),
            request_id=f"req-res-{uuid4().hex[:8]}",
        )
        await prev.orchestrator.resume(resume, f"run-res-{uuid4().hex[:8]}")
        snapshot = await prev.graph.aget_state(
            {"configurable": {"thread_id": str(prev.session_id)}}
        )
        if hasattr(prev.archive, "list_records"):
            records = await prev.archive.list_records(prev.session_id)
            audits = tuple(r.payload for r in records[before_audits:] if r.kind == "review.decided")
        else:
            audits = tuple(prev.writer.of_type(SSEEventType.REVIEW_DECIDED))
        return GraphRunResult(
            graph=prev.graph,
            snapshot=snapshot,
            writer=prev.writer,
            spies=prev.spies,
            classifier=prev.classifier,
            request=prev.request,
            orchestrator=prev.orchestrator,
            session_id=prev.session_id,
            review_audits=audits,
            archive=prev.archive,
        )


class TestNumericalGatesGraphFlow:
    def submit_call(self, call_id: str = "tc-submit-1", **overrides: Any) -> dict[str, Any]:
        return {
            "name": "submit_experiment_planning_report",
            "args": GateFixtures().report_args(**overrides),
            "id": call_id,
        }

    def assert_deny_forbidden_tokens(self, reason: str) -> None:
        for token in FORBIDDEN_TOKENS:
            assert token not in reason

    async def test_submit_without_solve_records_escalates_to_human_gate(self) -> None:
        support = ReviewGraphSessionRunner()
        result = await support.run([[self.submit_call()]])
        assert result.classifier.calls == []
        assert result.spies["submit_experiment_planning_report"].calls == []
        assert result.snapshot.values.get("pending_gate") is not None
        assert result.snapshot.interrupts
        review = result.reviews_for("submit_experiment_planning_report")[0]
        assert review["decision"] == "escalate"
        assert review["rule"] == "consequential_publication"
        assert review["code"] == "PUBLICATION_CONFIRMATION_REQUIRED"
        assert "自动核验" not in review["reason"]

    async def test_parallel_submit_with_other_tools_escalates_without_denial(self) -> None:
        support = ReviewGraphSessionRunner()
        result = await support.run(
            [
                [
                    {"name": "Bash", "args": {"command": "echo 1"}, "id": "tc-bash-p"},
                    self.submit_call(call_id="tc-sub-p"),
                ]
            ]
        )
        assert result.reviews_for("Bash")[0]["decision"] == "allow"
        assert result.spies["submit_experiment_planning_report"].calls == []
        submit_review = result.reviews_for("submit_experiment_planning_report")[0]
        assert submit_review["decision"] == "escalate"
        assert submit_review["rule"] == "consequential_publication"
        assert result.snapshot.values.get("pending_gate") is not None

    async def test_legacy_run_reference_fields_denied_by_argument_schema(self) -> None:
        support = ReviewGraphSessionRunner()
        for idx, overrides in enumerate(
            (
                {"run_refs": [{"tool_call_id": "tc-1", "run_id": "r-1", "purpose": "旧"}]},
                {
                    "quoted_metrics": [
                        {
                            "name": "能量",
                            "metric_key": "e",
                            "value": 1.0,
                            "unit": "eV",
                            "run_id": "r-1",
                            "tool_call_id": "tc-1",
                        }
                    ]
                },
            )
        ):
            result = await support.run(
                [[self.submit_call(call_id=f"tc-legacy-{idx}", **overrides)]]
            )
            assert result.spies["submit_experiment_planning_report"].calls == []
            assert result.classifier.calls == []
            assert result.snapshot.values.get("pending_gate") is None
            review = result.reviews_for("submit_experiment_planning_report")[0]
            assert review["decision"] == "deny"
            assert review["rule"] == "argument_schema"
            self.assert_deny_forbidden_tokens(review["reason"])

    async def test_removed_validate_tool_is_denied_and_never_invoked(self) -> None:
        support = ReviewGraphSessionRunner()
        result = await support.run(
            [
                [
                    {
                        "name": "validate_experiment_planning_report",
                        "args": GateFixtures().report_args(),
                        "id": "tc-validate-1",
                    }
                ]
            ]
        )
        assert result.classifier.calls == []
        review = result.reviews_for("validate_experiment_planning_report")[0]
        assert review["decision"] == "deny"
        assert review["rule"] == "capability_whitelist"

    async def test_team_task_completion_requires_no_evidence_refs(self) -> None:
        support = ReviewGraphSessionRunner()
        completed = await support.run(
            [
                [
                    {
                        "name": "update_team_task",
                        "args": {
                            "task_id": "tt-num",
                            "expected_version": 1,
                            "status": "completed",
                            "record_refs": [],
                        },
                        "id": "u-empty",
                    }
                ]
            ]
        )
        assert len(completed.spies["update_team_task"].calls) == 1
        assert completed.reviews_for("update_team_task")[0]["decision"] == "allow"

        with_raw_ref = await support.run(
            [
                [
                    {
                        "name": "update_team_task",
                        "args": {
                            "task_id": "tt-num",
                            "expected_version": 1,
                            "status": "completed",
                            "record_refs": [
                                "raw:11111111-1111-7111-8111-111111111111"
                            ],
                        },
                        "id": "u-raw",
                    }
                ]
            ]
        )
        assert len(with_raw_ref.spies["update_team_task"].calls) == 1
        assert with_raw_ref.reviews_for("update_team_task")[0]["decision"] == "allow"

        executing = await support.run(
            [
                [
                    {
                        "name": "update_team_task",
                        "args": {"task_id": "tt-num", "expected_version": 1, "status": "executing"},
                        "id": "u-exec",
                    }
                ]
            ]
        )
        assert executing.spies["update_team_task"].calls
        assert executing.reviews_for("update_team_task")[0]["decision"] == "allow"

    async def test_plain_text_end_and_bash_not_blocked_by_numerical_gates(self) -> None:
        support = ReviewGraphSessionRunner()
        text_only = await support.run(None)
        assert text_only.snapshot.values.get("pending_gate") is None
        assert text_only.reviews_for("submit_experiment_planning_report") == []

        bash_ok = await support.run(
            [[{"name": "Bash", "args": {"command": "python3 draft.py"}, "id": "tc-bash-ok"}]]
        )
        assert len(bash_ok.spies["Bash"].calls) == 1
        assert bash_ok.reviews_for("Bash")[0]["decision"] == "allow"

        bash_blocked = await support.run(
            [[{"name": "Bash", "args": {"command": "cat /docker.sock"}, "id": "tc-bash-den"}]]
        )
        assert bash_blocked.spies["Bash"].calls == []
        bash_review = bash_blocked.reviews_for("Bash")[0]
        assert bash_review["decision"] == "deny"
        assert bash_review["rule"] == "bash_command_policy"


class TestNumericalGatesHumanGate:
    def submit_call(self, call_id: str, **overrides: Any) -> dict[str, Any]:
        return {
            "name": "submit_experiment_planning_report",
            "args": GateFixtures().report_args(**overrides),
            "id": call_id,
        }

    async def test_edit_reevaluates_and_executes_valid_args(self) -> None:
        support = ReviewGraphSessionRunner()
        single_initial = await support.run([[self.submit_call("tc-g-single")]])
        assert single_initial.snapshot.values.get("pending_gate") is not None
        assert (
            single_initial.reviews_for("submit_experiment_planning_report")[0]["rule"]
            == "consequential_publication"
        )
        assert single_initial.classifier.calls == []
        assert single_initial.spies["submit_experiment_planning_report"].calls == []

        single_edit = await support.resume(
            single_initial,
            InterruptAction.EDIT,
            args=GateFixtures().report_args(goal="编辑后的目标"),
        )
        assert single_edit.classifier.calls == []
        assert len(single_edit.spies["submit_experiment_planning_report"].calls) == 1
        assert single_edit.snapshot.values.get("pending_gate") is None
        assert not single_edit.snapshot.interrupts

        legacy_initial = await support.run([[self.submit_call("tc-g-legacy")]])
        legacy_edit = await support.resume(
            legacy_initial,
            InterruptAction.EDIT,
            args=GateFixtures().report_args(
                run_refs=[{"tool_call_id": "tc-ok", "run_id": "run-ok", "purpose": "旧"}]
            ),
        )
        assert legacy_edit.classifier.calls == []
        assert legacy_edit.spies["submit_experiment_planning_report"].calls == []
        assert legacy_edit.snapshot.values.get("pending_gate") is None
        denied = next(
            p
            for p in legacy_edit.tool_payloads()
            if p.get("tool") == "submit_experiment_planning_report" and p.get("decision") == "deny"
        )
        assert denied["error"]["details"]["rule"] == "argument_schema"

    async def test_edit_allows_parallel_escalated_submits(self) -> None:
        support = ReviewGraphSessionRunner()
        support.build(None)
        assert support.last_execution is not None
        coordinator = support.last_execution.review
        pending = {
            "decisions": [
                {
                    "tool_call_id": f"tc-e{index}",
                    "tool_name": "submit_experiment_planning_report",
                    "mcp_server": "planning",
                    "args": GateFixtures().report_args(),
                    "decision": "escalate",
                    "review_result": "escalate",
                    "reason": "待确认",
                    "rule": "consequential_publication",
                    "code": "PUBLICATION_CONFIRMATION_REQUIRED",
                    "review_mode": "auto",
                }
                for index in (1, 2)
            ]
        }
        state = {
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "session_id": str(uuid4()),
            "request_id": "req-gate",
            "run_id": "run-gate",
            "active_skills": ["numerical_modeling"],
            "review_mode": "auto",
            "pending_gate": {"interrupt_id": "int-1"},
            "pending_review": pending,
        }
        updates = await coordinator.resolve_gate(
            state,
            {
                "action": InterruptAction.EDIT.value,
                "edits": {
                    "tc-e1": GateFixtures().report_args(goal="编辑后的目标一"),
                    "tc-e2": GateFixtures().report_args(goal="编辑后的目标二"),
                },
            },
        )
        decisions = updates["pending_review"]["decisions"]
        assert all(d["decision"] == "allow" for d in decisions)
        assert all(d["rule"] == "human_edit" for d in decisions)

    async def test_confirm_does_not_rerun_rules_and_executes(self) -> None:
        support = ReviewGraphSessionRunner()
        initial = await support.run([[self.submit_call("tc-confirm-1")]])
        assert (
            initial.reviews_for("submit_experiment_planning_report")[0]["rule"]
            == "consequential_publication"
        )
        assert initial.reviews_for("submit_experiment_planning_report")[0]["reason"] == (
            "提交实验规划报告会发布正式产物卡片，请核对报告内容与数值后再决定。"
        )
        assert initial.classifier.calls == []
        confirmed = await support.resume(initial, InterruptAction.CONFIRM)
        assert confirmed.classifier.calls == []
        assert len(confirmed.spies["submit_experiment_planning_report"].calls) == 1
        assert confirmed.snapshot.values.get("pending_gate") is None


class TestDefaultStackWithoutEvidenceSources:
    def stack(self) -> ExecutionStack:
        fixtures = GateFixtures()
        catalog = fixtures.catalog()
        skills = SkillRegistry(
            [
                SkillDefinition(
                    id="numerical_modeling",
                    name="数值建模与实验规划",
                    description="数值建模与实验规划",
                    instructions="",
                    bound_tools=(
                        "Bash",
                        "solve_model",
                        "submit_experiment_planning_report",
                        "update_team_task",
                    ),
                )
            ]
        )
        return ExecutionStack(
            llm=ScriptedToolModel(turns=[AIMessage(content="好的")]),
            tools={},
            skills=skills,
            catalog=catalog,
            policy=ReviewPolicy(DeterministicReviewRules.default(skills, catalog)),
            events=GateEventWriter(),
            operations=None,
            archive=InMemoryArchiveRecorder(),
            declarations=None,
        )

    def state(self, tool_calls: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "session_id": str(uuid4()),
            "request_id": "req-default-stack",
            "run_id": "run-default-stack",
            "active_skills": ["numerical_modeling"],
            "review_mode": ReviewMode.AUTO.value,
            "messages": [AIMessage(content="", tool_calls=tool_calls)],
        }

    async def test_team_task_completion_allowed_without_evidence_sources(self) -> None:
        stack = self.stack()
        updates = await stack.review.auto_review(
            self.state(
                [
                    {
                        "name": "update_team_task",
                        "args": {
                            "task_id": "tt-num",
                            "expected_version": 1,
                            "status": "completed",
                        },
                        "id": "tc-default-task",
                    }
                ]
            )
        )
        decision = updates["pending_review"]["decisions"][0]
        assert decision["rule"] != "numerical_team_task_completion"
        assert decision["decision"] == ReviewDecision.ALLOW.value

    async def test_submit_escalates_to_human_gate_without_evidence_sources(self) -> None:
        stack = self.stack()
        updates = await stack.review.auto_review(
            self.state(
                [
                    {
                        "name": "submit_experiment_planning_report",
                        "args": GateFixtures().report_args(),
                        "id": "tc-default-submit",
                    }
                ]
            )
        )
        decision = updates["pending_review"]["decisions"][0]
        assert decision["decision"] == "escalate"
        assert decision["rule"] == "consequential_publication"
        assert updates["pending_gate"] is not None
