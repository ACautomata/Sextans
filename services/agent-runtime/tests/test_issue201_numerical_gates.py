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
from runtime.app.review.ports import FormalSolveEvidence, TeamTaskReviewEvidence
from runtime.app.review.rules import (
    BashCommandPolicyRule,
    CallRateRule,
    DeterministicReviewRules,
    NumericalTeamTaskCompletionRule,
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
        assert context.confirmed_solve_runs == ()
        assert context.solve_records_loaded is True
        assert context.team_tasks == ()
        assert context.team_tasks_loaded is True
        assert context.verified_planning_report_ids == frozenset()
        assert "in_flight_solve_tool_call_ids" not in ReviewContext.__dataclass_fields__

        rules = DeterministicReviewRules.default(fixtures.skills(), fixtures.catalog())
        names = [type(rule).__name__ for rule in rules._rules]
        assert "NumericalPlanReferenceRule" not in names
        assert names.index("BashCommandPolicyRule") < names.index(
            "NumericalTeamTaskCompletionRule"
        )
        assert names.index("NumericalTeamTaskCompletionRule") < names.index("CallRateRule")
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
            confirmed_solve_runs=(),
            solve_records_loaded=False,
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
            solve_records_loaded=False,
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


class TestNumericalTeamTaskCompletionRule:
    def test_non_completion_and_non_numerical_tasks_pass_unchanged(self) -> None:
        fixtures = GateFixtures()
        rule = NumericalTeamTaskCompletionRule()
        context = fixtures.context(
            team_tasks=(
                {"id": "task-1", "requires_numerical": False, "record_refs": []},
                {"id": "task-2", "requires_numerical": True, "record_refs": []},
            )
        )
        for tool, args in (
            ("Bash", {"command": "python3 draft.py"}),
            ("solve_model", {"code": "print(1)"}),
            ("update_team_task", {"task_id": "task-2", "status": "executing"}),
            ("update_team_task", {"task_id": "task-1", "status": "completed"}),
            ("update_team_task", {"task_id": "missing", "status": "completed"}),
        ):
            assert rule.check(ReviewRequest("tc-1", tool, args), context) is None

    def test_scope_load_failure_denies_only_completed_status(self) -> None:
        fixtures = GateFixtures()
        rule = NumericalTeamTaskCompletionRule()
        context = fixtures.context(team_tasks_loaded=False)
        denied = rule.check(
            ReviewRequest("tc-1", "update_team_task", {"task_id": "t", "status": "completed"}),
            context,
        )
        assert denied is not None
        assert denied.rule == "numerical_team_task_completion"
        assert denied.code == "NUMERICAL_TASK_SCOPE_UNAVAILABLE"
        for token in FORBIDDEN_TOKENS:
            assert token not in denied.message
        assert (
            rule.check(
                ReviewRequest("tc-1", "update_team_task", {"task_id": "t", "status": "blocked"}),
                context,
            )
            is None
        )

    def test_numerical_task_evidence_rules_merge_and_validate(self) -> None:
        fixtures = GateFixtures()
        rule = NumericalTeamTaskCompletionRule()
        base_context = fixtures.context(
            team_tasks=(
                {
                    "id": "task-num",
                    "requires_numerical": True,
                    "record_refs": [],
                },
            ),
            confirmed_solve_runs=({"tool_call_id": "tc-solve-1", "run_id": "run-1", "params": {}},),
            verified_planning_report_ids=frozenset({"report-uuid-1"}),
        )

        def check(args: dict[str, Any], context: ReviewContext = base_context):
            return rule.check(ReviewRequest("tc-update", "update_team_task", args), context)

        empty = check({"task_id": "task-num", "status": "completed"})
        assert empty is not None
        assert empty.code == "NUMERICAL_TASK_EVIDENCE_REQUIRED"
        for token in FORBIDDEN_TOKENS:
            assert token not in empty.message

        invalid = check(
            {
                "task_id": "task-num",
                "status": "completed",
                "record_refs": ["bash-call-id", "unverified-report"],
            }
        )
        assert invalid is not None
        assert invalid.code == "NUMERICAL_TASK_EVIDENCE_INVALID"
        for token in FORBIDDEN_TOKENS:
            assert token not in invalid.message

        for refs in (["tc-solve-1"], ["run-1"], ["report-uuid-1"]):
            assert (
                check(
                    {
                        "task_id": "task-num",
                        "status": "completed",
                        "record_refs": refs,
                    }
                )
                is None
            )

        existing_only_context = fixtures.context(
            team_tasks=(
                {
                    "id": "task-num",
                    "task_id": "task-num",
                    "requires_numerical": True,
                    "record_refs": ["run-1"],
                },
            ),
            confirmed_solve_runs=({"tool_call_id": "tc-solve-1", "run_id": "run-1", "params": {}},),
        )
        assert check({"task_id": "task-num", "status": "completed"}, existing_only_context) is None

        existing_plus_incoming_context = fixtures.context(
            team_tasks=(
                {
                    "id": "task-num",
                    "requires_numerical": True,
                    "record_refs": ["draft-only-ref"],
                },
            ),
            confirmed_solve_runs=({"tool_call_id": "tc-solve-1", "run_id": "run-1", "params": {}},),
        )
        assert (
            check(
                {"task_id": "task-num", "status": "completed", "record_refs": ["tc-solve-1"]},
                existing_plus_incoming_context,
            )
            is None
        )

        bad_string_refs = check(
            {"task_id": "task-num", "status": "completed", "record_refs": "tc-solve-1"}
        )
        assert bad_string_refs is not None
        assert bad_string_refs.code == "NUMERICAL_TASK_EVIDENCE_REQUIRED"


class TestCreateTeamTaskCatalogRequiresNumerical:
    async def test_catalog_create_schema_has_optional_flag_and_update_rejects_it(self) -> None:
        catalog = ToolCatalog.default()
        create_def = catalog.get("create_team_task")
        update_def = catalog.get("update_team_task")
        assert create_def is not None and update_def is not None
        props = create_def.args_schema["properties"]
        assert props["requires_numerical"] == {"type": "boolean", "default": False}
        assert list(props).index("requires_numerical") <= 4
        assert "requires_numerical" not in create_def.args_schema["required"]
        assert "requires_numerical" in create_def.description
        assert "创建后不可修改" in create_def.description
        assert "requires_numerical" not in update_def.args_schema["properties"]

        fixtures = GateFixtures()
        rules = DeterministicReviewRules.default(fixtures.skills(), catalog)
        policy = ReviewPolicy(rules, None)
        context = fixtures.context()
        allowed = await policy.review(
            ReviewRequest(
                "tc-c",
                "create_team_task",
                {
                    "title": "数值任务",
                    "assignee_actor_id": "main",
                    "requires_numerical": True,
                },
            ),
            context,
        )
        assert allowed.decision == ReviewDecision.ALLOW
        denied = await policy.review(
            ReviewRequest(
                "tc-u",
                "update_team_task",
                {
                    "task_id": "t1",
                    "expected_version": 1,
                    "status": "executing",
                    "requires_numerical": True,
                },
            ),
            context,
        )
        assert denied.decision == ReviewDecision.DENY
        assert denied.rule == "argument_schema"


class FakeFormalSolveSource:
    def __init__(
        self,
        evidence: FormalSolveEvidence | None = None,
        error: Exception | None = None,
    ) -> None:
        self.evidence = evidence or FormalSolveEvidence()
        self.error = error
        self.calls: list[tuple[str, str]] = []

    async def fetch_solve_records(self, tenant_id: str, session_id: str) -> FormalSolveEvidence:
        self.calls.append((tenant_id, session_id))
        if self.error is not None:
            raise self.error
        return self.evidence


class FakeTeamTaskSource:
    def __init__(
        self,
        evidence: TeamTaskReviewEvidence | None = None,
        error: Exception | None = None,
    ) -> None:
        self.evidence = evidence or TeamTaskReviewEvidence()
        self.error = error
        self.calls: list[tuple[str, str]] = []

    async def fetch_team_task_evidence(
        self, tenant_id: str, session_id: str
    ) -> TeamTaskReviewEvidence:
        self.calls.append((tenant_id, session_id))
        if self.error is not None:
            raise self.error
        return self.evidence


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
    solve_source: FakeFormalSolveSource
    team_source: FakeTeamTaskSource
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
        solve_source = kwargs.get("solve_source") or FakeFormalSolveSource()
        team_source = kwargs.get("team_source") or FakeTeamTaskSource()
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
            formal_solve_source=solve_source,
            team_task_source=team_source,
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
            solve_source,
            team_source,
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
            solve_source,
            team_source,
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
            solve_source=solve_source,
            team_source=team_source,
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
            solve_source=prev.solve_source,
            team_source=prev.team_source,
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

    async def test_submit_without_solve_records_escalates_and_never_prefetches(self) -> None:
        support = ReviewGraphSessionRunner()
        solve_source = FakeFormalSolveSource(error=RuntimeError("must not be called"))
        result = await support.run(
            [[self.submit_call()]],
            solve_source=solve_source,
        )
        assert solve_source.calls == []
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
        solve_source = FakeFormalSolveSource(error=RuntimeError("must not be called"))
        result = await support.run(
            [
                [
                    {"name": "Bash", "args": {"command": "echo 1"}, "id": "tc-bash-p"},
                    self.submit_call(call_id="tc-sub-p"),
                ]
            ],
            solve_source=solve_source,
        )
        assert result.reviews_for("Bash")[0]["decision"] == "allow"
        assert result.spies["submit_experiment_planning_report"].calls == []
        assert solve_source.calls == []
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

    async def test_team_task_completion_gate_and_on_demand_prefetch(self) -> None:
        support = ReviewGraphSessionRunner()
        team_source = FakeTeamTaskSource(
            TeamTaskReviewEvidence(
                team_tasks=(
                    {"id": "tt-num", "requires_numerical": True, "record_refs": []},
                    {"id": "tt-plain", "requires_numerical": False, "record_refs": []},
                ),
                verified_report_ids=frozenset({"report-ok"}),
            )
        )
        solve_source = FakeFormalSolveSource(
            FormalSolveEvidence(
                confirmed_runs=(
                    {"tool_call_id": "tc-solve-9", "run_id": "run-solve-9", "params": {}},
                )
            )
        )
        no_refs = await support.run(
            [
                [
                    {
                        "name": "update_team_task",
                        "args": {"task_id": "tt-num", "expected_version": 1, "status": "completed"},
                        "id": "u-empty",
                    }
                ]
            ],
            team_source=team_source,
            solve_source=solve_source,
        )
        assert no_refs.spies["update_team_task"].calls == []
        decision = no_refs.reviews_for("update_team_task")[0]
        assert decision["decision"] == "deny"
        assert decision["rule"] == "numerical_team_task_completion"
        assert decision["code"] == "NUMERICAL_TASK_EVIDENCE_REQUIRED"
        assert self.assert_deny_forbidden_tokens(decision["reason"]) is None

        for idx, refs in enumerate((["tc-solve-9"], ["run-solve-9"], ["report-ok"])):
            ok = await support.run(
                [
                    [
                        {
                            "name": "update_team_task",
                            "args": {
                                "task_id": "tt-num",
                                "expected_version": 1,
                                "status": "completed",
                                "record_refs": refs,
                            },
                            "id": f"u-ok-{idx}",
                        }
                    ]
                ],
                team_source=team_source,
                solve_source=solve_source,
            )
            assert len(ok.spies["update_team_task"].calls) == 1
            assert ok.reviews_for("update_team_task")[0]["decision"] == "allow"

        plain = await support.run(
            [
                [
                    {
                        "name": "update_team_task",
                        "args": {
                            "task_id": "tt-plain",
                            "expected_version": 1,
                            "status": "completed",
                        },
                        "id": "u-plain",
                    }
                ]
            ],
            team_source=team_source,
            solve_source=solve_source,
        )
        assert len(plain.spies["update_team_task"].calls) == 1

        failing_team = await support.run(
            [
                [
                    {
                        "name": "update_team_task",
                        "args": {
                            "task_id": "tt-num",
                            "expected_version": 1,
                            "status": "completed",
                            "record_refs": ["report-ok"],
                        },
                        "id": "u-fail",
                    }
                ]
            ],
            team_source=FakeTeamTaskSource(error=RuntimeError("artifact read denied")),
            solve_source=solve_source,
        )
        assert failing_team.spies["update_team_task"].calls == []
        assert failing_team.reviews_for("update_team_task")[0]["code"] == (
            "NUMERICAL_TASK_SCOPE_UNAVAILABLE"
        )

        # Non-completed update_team_task and submit do not trigger team source prefetch.
        fresh_team = FakeTeamTaskSource()
        fresh_solve = FakeFormalSolveSource()
        executing = await support.run(
            [
                [
                    {
                        "name": "update_team_task",
                        "args": {"task_id": "tt-num", "expected_version": 1, "status": "executing"},
                        "id": "u-exec",
                    }
                ]
            ],
            team_source=fresh_team,
            solve_source=fresh_solve,
        )
        assert executing.spies["update_team_task"].calls
        assert fresh_team.calls == []
        assert fresh_solve.calls == []

        fresh_solve2 = FakeFormalSolveSource(error=RuntimeError("must not be called"))
        submit_only = await support.run(
            [[self.submit_call()]],
            team_source=fresh_team,
            solve_source=fresh_solve2,
        )
        assert (
            submit_only.reviews_for("submit_experiment_planning_report")[0]["decision"]
            == "escalate"
        )
        assert (
            submit_only.reviews_for("submit_experiment_planning_report")[0]["rule"]
            == "consequential_publication"
        )
        assert fresh_team.calls == []
        assert fresh_solve2.calls == []

    async def test_plain_text_end_and_bash_not_blocked_by_numerical_gates(self) -> None:
        support = ReviewGraphSessionRunner()
        solve_source = FakeFormalSolveSource(error=RuntimeError("must not be called"))
        team_source = FakeTeamTaskSource(error=RuntimeError("must not be called"))
        text_only = await support.run(None, solve_source=solve_source, team_source=team_source)
        assert text_only.snapshot.values.get("pending_gate") is None
        assert text_only.reviews_for("submit_experiment_planning_report") == []
        assert solve_source.calls == []
        assert team_source.calls == []

        bash_ok = await support.run(
            [[{"name": "Bash", "args": {"command": "python3 draft.py"}, "id": "tc-bash-ok"}]],
            solve_source=solve_source,
            team_source=team_source,
        )
        assert len(bash_ok.spies["Bash"].calls) == 1
        assert bash_ok.reviews_for("Bash")[0]["decision"] == "allow"
        assert solve_source.calls == []
        assert team_source.calls == []

        bash_blocked = await support.run(
            [[{"name": "Bash", "args": {"command": "cat /docker.sock"}, "id": "tc-bash-den"}]],
            solve_source=solve_source,
            team_source=team_source,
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

    async def test_edit_reevaluates_without_solve_prefetch_and_executes_valid_args(self) -> None:
        support = ReviewGraphSessionRunner()
        solve_source = FakeFormalSolveSource(error=RuntimeError("must not be called"))
        single_initial = await support.run(
            [[self.submit_call("tc-g-single")]],
            solve_source=solve_source,
        )
        assert single_initial.snapshot.values.get("pending_gate") is not None
        assert (
            single_initial.reviews_for("submit_experiment_planning_report")[0]["rule"]
            == "consequential_publication"
        )
        assert single_initial.classifier.calls == []
        assert single_initial.spies["submit_experiment_planning_report"].calls == []
        assert solve_source.calls == []

        single_edit = await support.resume(
            single_initial,
            InterruptAction.EDIT,
            args=GateFixtures().report_args(goal="编辑后的目标"),
        )
        assert solve_source.calls == []
        assert single_edit.classifier.calls == []
        assert len(single_edit.spies["submit_experiment_planning_report"].calls) == 1
        assert single_edit.snapshot.values.get("pending_gate") is None
        assert not single_edit.snapshot.interrupts

        legacy_initial = await support.run(
            [[self.submit_call("tc-g-legacy")]],
            solve_source=solve_source,
        )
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

    async def test_edit_allows_parallel_escalated_submits_without_solve_evidence(self) -> None:
        support = ReviewGraphSessionRunner()
        support.build(None, solve_source=FakeFormalSolveSource(error=RuntimeError("no fetch")))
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


class TestUninjectedSourcesCompatibility:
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
            "request_id": "req-uninjected",
            "run_id": "run-uninjected",
            "active_skills": ["numerical_modeling"],
            "review_mode": ReviewMode.AUTO.value,
            "messages": [AIMessage(content="", tool_calls=tool_calls)],
        }

    async def test_no_team_source_keeps_non_numerical_completion_unchanged(self) -> None:
        stack = self.stack()
        updates = await stack.review.auto_review(
            self.state(
                [
                    {
                        "name": "update_team_task",
                        "args": {
                            "task_id": "tt-plain",
                            "expected_version": 1,
                            "status": "completed",
                        },
                        "id": "tc-uninjected-task",
                    }
                ]
            )
        )
        decision = updates["pending_review"]["decisions"][0]
        assert decision["rule"] != "numerical_team_task_completion"
        assert decision["decision"] != ReviewDecision.DENY.value

    async def test_no_solve_source_still_escalates_submit_to_human_gate(self) -> None:
        stack = self.stack()
        updates = await stack.review.auto_review(
            self.state(
                [
                    {
                        "name": "submit_experiment_planning_report",
                        "args": GateFixtures().report_args(),
                        "id": "tc-uninjected-submit",
                    }
                ]
            )
        )
        decision = updates["pending_review"]["decisions"][0]
        assert decision["decision"] == "escalate"
        assert decision["rule"] == "consequential_publication"
        assert updates["pending_gate"] is not None
