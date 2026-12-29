from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from adapter.db.archive.repository import DjangoRawArchiveRepository
from adapter.db.session.models import Session as SessionRow
from adapter.db.session.models import ToolCall as ToolCallRow
from adapter.events.consumer import EventConsumer
from adapter.storage.archive import InMemoryRawObjectStore
from asgiref.sync import sync_to_async
from django.conf import settings
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.archive.adapter import DjangoArchiveRecorder
from runtime.app.archive.memory import InMemoryArchiveRecorder
from runtime.app.archive.repository import ArchiveRecorder
from runtime.app.execution.stack import ExecutionStack
from runtime.app.gate.idempotency import InMemoryIdempotencyStore
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.review.model import (
    ClassifierVerdict,
    ReviewContext,
    ReviewOutcome,
    ReviewRequest,
)
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.ports import FormalSolveEvidence, TeamTaskReviewEvidence
from runtime.app.review.rules import (
    BashCommandPolicyRule,
    CallRateRule,
    DeterministicReviewRules,
    NumericalPlanReferenceRule,
    NumericalTeamTaskCompletionRule,
)
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition
from runtime.app.skills.registry import SkillDefinition, SkillRegistry
from sextans.contracts import (
    InterruptAction,
    InterruptResponse,
    ReviewDecision,
    ReviewMode,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEvent,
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
    """Self-built tool catalog and skill registry including report submission."""

    def submit_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="submit_experiment_planning_report",
            mcp_server="planning",
            side_effecting=True,
            description="提交实验规划报告",
            args_schema={
                "type": "object",
                "properties": {
                    "report": {
                        "type": "object",
                        "properties": {
                            "goal": {"type": "string", "minLength": 1},
                            "model_rationale": {"type": "string", "minLength": 1},
                            "quoted_metrics": {"type": "array"},
                            "run_refs": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "tool_call_id": {"type": "string"},
                                        "run_id": {"type": "string"},
                                        "purpose": {"type": "string"},
                                    },
                                },
                            },
                        },
                        "required": ["goal", "model_rationale", "quoted_metrics", "run_refs"],
                        "additionalProperties": False,
                    },
                    "operation_id": {"type": "string"},
                    "tool_call_id": {"type": "string"},
                },
                "required": ["report"],
                "additionalProperties": False,
            },
        )

    def catalog(self) -> ToolCatalog:
        base = ToolCatalog.default()
        names = (
            "Bash",
            "solve_model",
            "get_run_result",
            "create_team_task",
            "update_team_task",
            "list_team_tasks",
        )
        tools = [base.get(name) for name in names]
        return ToolCatalog(
            [
                *(item for item in tools if item is not None),
                self.submit_definition(),
                ToolDefinition(
                    name="validate_experiment_planning_report",
                    mcp_server="planning",
                    description="核验实验规划方案",
                    args_schema={
                        "type": "object",
                        "properties": {"report": {"type": "object"}},
                        "required": ["report"],
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="search_experiment_planning_reports",
                    mcp_server="planning",
                    description="检索历史实验规划报告",
                    args_schema={
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "additionalProperties": False,
                    },
                ),
            ]
        )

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
                        "validate_experiment_planning_report",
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

    def report_args(self, refs: Any = None) -> dict[str, Any]:
        resolved = (
            [{"tool_call_id": "tc-1", "run_id": "run-1", "purpose": "主计算"}]
            if refs is None
            else refs
        )
        return {
            "report": {
                "goal": "优化吸附自由能",
                "model_rationale": "基于已求解模型",
                "quoted_metrics": [{"name": "能量", "metric_key": "e", "value": 1.0, "unit": "eV"}],
                "run_refs": resolved,
            }
        }


class SpyClassifier:
    def __init__(self) -> None:
        self.calls: list[ReviewRequest] = []

    async def classify(self, request: ReviewRequest, context: ReviewContext) -> ClassifierVerdict:
        self.calls.append(request)
        return ClassifierVerdict(ReviewDecision.ALLOW, "符合当前任务范围")


class TestNumericalPlanReferenceRule:
    def test_review_context_defaults_and_rule_chain_order(self) -> None:
        fixtures = GateFixtures()
        context = fixtures.context()
        assert context.batch_tool_calls == ()
        assert context.confirmed_solve_runs == ()
        assert context.in_flight_solve_tool_call_ids == frozenset()
        assert context.solve_records_loaded is True
        assert context.team_tasks == ()
        assert context.team_tasks_loaded is True
        assert context.verified_planning_report_ids == frozenset()

        rules = DeterministicReviewRules.default(fixtures.skills(), fixtures.catalog())
        names = [type(rule).__name__ for rule in rules._rules]
        assert names.index("BashCommandPolicyRule") < names.index("NumericalPlanReferenceRule")
        assert names.index("NumericalPlanReferenceRule") < names.index(
            "NumericalTeamTaskCompletionRule"
        )
        assert names.index("NumericalTeamTaskCompletionRule") < names.index("CallRateRule")
        assert isinstance(rules._rules[names.index("BashCommandPolicyRule")], BashCommandPolicyRule)
        assert isinstance(rules._rules[names.index("CallRateRule")], CallRateRule)

    def test_parallel_batch_is_denied_before_other_checks(self) -> None:
        fixtures = GateFixtures()
        rule = NumericalPlanReferenceRule()
        for batch in (
            (
                {"tool_call_id": "tc-solve", "tool_name": "solve_model", "args": {}},
                {
                    "tool_call_id": "tc-sub",
                    "tool_name": "submit_experiment_planning_report",
                    "args": {},
                },
            ),
            (
                {"tool_call_id": "tc-bash", "tool_name": "Bash", "args": {}},
                {
                    "tool_call_id": "tc-sub",
                    "tool_name": "submit_experiment_planning_report",
                    "args": {},
                },
            ),
            (
                {
                    "tool_call_id": "tc-sub-a",
                    "tool_name": "submit_experiment_planning_report",
                    "args": {},
                },
                {
                    "tool_call_id": "tc-sub-b",
                    "tool_name": "submit_experiment_planning_report",
                    "args": {},
                },
            ),
            ({"tool_name": "Bash", "args": {}},),
        ):
            context = fixtures.context(batch_tool_calls=batch)
            violation = rule.check(
                ReviewRequest(
                    "tc-sub",
                    "submit_experiment_planning_report",
                    fixtures.report_args(),
                ),
                context,
            )
            assert violation is not None
            assert violation.rule == "numerical_plan_reference"
            assert violation.code == "NUMERICAL_PLAN_PARALLEL_SOLVE"
            assert "单独一轮" in violation.message
            for token in FORBIDDEN_TOKENS:
                assert token not in violation.message

    def test_prefetch_unavailable_and_missing_confirmed_solve_denied(self) -> None:
        fixtures = GateFixtures()
        rule = NumericalPlanReferenceRule()
        single_batch = (
            {
                "tool_call_id": "tc-sub",
                "tool_name": "submit_experiment_planning_report",
                "args": {},
            },
        )
        request = ReviewRequest(
            "tc-sub", "submit_experiment_planning_report", fixtures.report_args()
        )
        unavailable = rule.check(
            request,
            fixtures.context(
                batch_tool_calls=single_batch,
                solve_records_loaded=False,
                confirmed_solve_runs=({"tool_call_id": "tc-1", "run_id": "run-1"},),
            ),
        )
        assert unavailable is not None
        assert unavailable.code == "NUMERICAL_SOLVE_RECORDS_UNAVAILABLE"
        assert "暂时无法核对正式计算记录" in unavailable.message

        bash_only = rule.check(
            request,
            fixtures.context(
                batch_tool_calls=single_batch,
                confirmed_solve_runs=(),
            ),
        )
        assert bash_only is not None
        assert bash_only.code == "NUMERICAL_SOLVE_REQUIRED"
        assert "草稿试跑" in bash_only.message

    async def test_valid_evidence_is_not_denied_and_skips_classifier_when_rules_allow(
        self,
    ) -> None:
        fixtures = GateFixtures()
        classifier = SpyClassifier()
        policy = ReviewPolicy(
            DeterministicReviewRules.default(fixtures.skills(), fixtures.catalog()),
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
            confirmed_solve_runs=(
                {"tool_call_id": "tc-1", "run_id": "run-1", "params": {"x": 1.0}},
            ),
        )
        outcome = await policy.review(
            ReviewRequest("tc-sub", "submit_experiment_planning_report", fixtures.report_args()),
            context,
        )
        assert outcome.decision != ReviewDecision.DENY
        assert outcome.rule != "numerical_plan_reference"
        assert len(classifier.calls) == 1

    def test_remaining_reference_branches_in_specified_order(self) -> None:
        fixtures = GateFixtures()
        rule = NumericalPlanReferenceRule()
        confirmed = ({"tool_call_id": "tc-1", "run_id": "run-1", "params": {}},)
        single_batch = (
            {
                "tool_call_id": "tc-sub",
                "tool_name": "submit_experiment_planning_report",
                "args": {},
            },
        )

        def check(args: dict[str, Any], **overrides: Any):
            values: dict[str, Any] = {
                "batch_tool_calls": single_batch,
                "confirmed_solve_runs": confirmed,
            }
            values.update(overrides)
            return rule.check(
                ReviewRequest("tc-sub", "submit_experiment_planning_report", args),
                fixtures.context(**values),
            )

        empty_args = fixtures.report_args(refs=[])
        not_list_args = fixtures.report_args(refs="not-a-list")
        for args in (empty_args, not_list_args, {}, {"report": {"run_refs": []}}):
            violation = check(args)
            assert violation is not None
            assert violation.code == "NUMERICAL_PLAN_REFERENCE_EMPTY"
            assert violation.message == "请提供至少一条正式计算引用。"

        in_flight = check(
            fixtures.report_args(refs=[{"tool_call_id": "tc-inflight", "run_id": "r"}]),
            in_flight_solve_tool_call_ids=frozenset({"tc-inflight"}),
            solve_records_loaded=False,
        )
        assert in_flight is not None and in_flight.code == "NUMERICAL_SOLVE_RECORDS_UNAVAILABLE"

        in_flight_after = check(
            fixtures.report_args(refs=[{"tool_call_id": "tc-inflight", "run_id": "r"}]),
            in_flight_solve_tool_call_ids=frozenset({"tc-inflight"}),
        )
        assert in_flight_after is not None
        assert in_flight_after.code == "CITED_RUN_STILL_RUNNING"
        assert "仍在后台运行" in in_flight_after.message

        for bad_refs in (
            [{"tool_call_id": "tc-missing", "run_id": "run-1"}],
            [{"tool_call_id": "tc-other-session", "run_id": "run-1"}],
            [{"tool_call_id": "tc-bash", "run_id": "run-1"}],
            ["not-a-dict"],
            [{"run_id": "run-1"}],
            [{"tool_call_id": "", "run_id": "run-1"}],
            [
                {"tool_call_id": "tc-1", "run_id": "run-1"},
                {"tool_call_id": "tc-failed", "run_id": "r-f"},
            ],
        ):
            violation = check(fixtures.report_args(refs=bad_refs))
            assert violation is not None
            assert violation.code == "CITED_RUN_NOT_SUCCEEDED"
            assert "草稿试跑" in violation.message
            for token in FORBIDDEN_TOKENS:
                assert token not in violation.message

        mismatch = check(
            fixtures.report_args(refs=[{"tool_call_id": "tc-1", "run_id": "wrong-run"}])
        )
        assert mismatch is not None
        assert mismatch.code == "CITED_RUN_ID_MISMATCH"
        assert "运行编号" in mismatch.message
        missing_run_id = check(fixtures.report_args(refs=[{"tool_call_id": "tc-1"}]))
        assert missing_run_id is not None
        assert missing_run_id.code == "CITED_RUN_ID_MISMATCH"

        mixed_in_flight_and_missing = check(
            fixtures.report_args(
                refs=[
                    {"tool_call_id": "tc-missing", "run_id": "r-x"},
                    {"tool_call_id": "tc-inflight", "run_id": "r-y"},
                ]
            ),
            in_flight_solve_tool_call_ids=frozenset({"tc-inflight"}),
        )
        assert mixed_in_flight_and_missing is not None
        assert mixed_in_flight_and_missing.code == "CITED_RUN_STILL_RUNNING"

        top_level_ok = check({"run_refs": [{"tool_call_id": "tc-1", "run_id": "run-1"}]})
        assert top_level_ok is None
        top_level_bad = check({"run_refs": []})
        assert top_level_bad is not None
        assert top_level_bad.code == "NUMERICAL_PLAN_REFERENCE_EMPTY"

    def test_non_gated_tools_are_never_intercepted(self) -> None:
        fixtures = GateFixtures()
        rule = NumericalPlanReferenceRule()
        context = fixtures.context(
            batch_tool_calls=(
                {"tool_call_id": "a", "tool_name": "Bash", "args": {}},
                {"tool_call_id": "b", "tool_name": "solve_model", "args": {}},
            ),
            solve_records_loaded=False,
        )
        for tool in (
            "solve_model",
            "get_run_result",
            "Bash",
            "validate_experiment_planning_report",
            "search_experiment_planning_reports",
            "update_team_task",
        ):
            assert rule.check(ReviewRequest("id-1", tool, {}), context) is None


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


class EscalateSubmitReviewPolicy:
    """Test double emulating consequential_publication by wrapping ReviewPolicy."""

    def __init__(self, inner: ReviewPolicy) -> None:
        self._inner = inner
        self.escalate_calls: list[str] = []

    @property
    def max_calls_per_window(self) -> int:
        return self._inner.max_calls_per_window

    @property
    def window_seconds(self) -> int:
        return self._inner.window_seconds

    def evaluate_rules(self, request: ReviewRequest, context: ReviewContext) -> Any:
        return self._inner.evaluate_rules(request, context)

    async def review(
        self,
        request: ReviewRequest,
        context: ReviewContext,
        *,
        use_classifier: bool = True,
    ) -> ReviewOutcome:
        outcome = await self._inner.review(request, context, use_classifier=False)
        if (
            outcome.decision == ReviewDecision.ALLOW
            and request.tool_name == "submit_experiment_planning_report"
        ):
            self.escalate_calls.append(request.tool_call_id)
            return ReviewOutcome(
                decision=ReviewDecision.ESCALATE,
                reason=(
                    "提交实验规划报告会生成正式候选产物，"
                    "自动核验不能替代独立人工确认，请核对报告依据与数值后再决定。"
                ),
                rule="consequential_publication",
                code="PUBLICATION_CONFIRMATION_REQUIRED",
                source="rules",
            )
        return await self._inner.review(request, context, use_classifier=use_classifier)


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
            "validate_experiment_planning_report",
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
    def submit_call(self, refs: Any = None, call_id: str = "tc-submit-1") -> dict[str, Any]:
        resolved = (
            [{"tool_call_id": "tc-ok", "run_id": "run-ok", "purpose": "依据"}]
            if refs is None
            else refs
        )
        return {
            "name": "submit_experiment_planning_report",
            "args": GateFixtures().report_args(refs=resolved),
            "id": call_id,
        }

    def assert_deny_forbidden_tokens(self, reason: str) -> None:
        for token in FORBIDDEN_TOKENS:
            assert token not in reason

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    async def test_bash_only_history_denies_submit_with_full_audit_and_zero_mcp(
        self,
    ) -> None:
        settings.RAW_ARCHIVE_STORE = InMemoryRawObjectStore()
        try:
            session_id, tenant_id, user_id = uuid4(), uuid4(), uuid4()
            now = datetime.now(UTC)
            await sync_to_async(SessionRow.objects.using("session").create)(
                id=session_id,
                tenant_id=tenant_id,
                user_id=user_id,
                kind="research_task",
                status="active",
                created_at=now,
                updated_at=now,
            )
            repository = DjangoRawArchiveRepository(objects=InMemoryRawObjectStore())
            archive = DjangoArchiveRecorder(repository)
            support = ReviewGraphSessionRunner()
            result = await support.run(
                [
                    [{"name": "Bash", "args": {"command": "python3 draft.py"}, "id": "tc-bash-1"}],
                    [self.submit_call()],
                ],
                solve_source=FakeFormalSolveSource(FormalSolveEvidence(confirmed_runs=())),
                session_id=session_id,
                tenant_id=tenant_id,
                user_id=user_id,
                archive=archive,
            )

            assert len(result.spies["Bash"].calls) == 1
            assert result.spies["submit_experiment_planning_report"].calls == []
            assert len(result.classifier.calls) == 1
            assert result.classifier.calls[0].tool_name == "Bash"
            assert result.snapshot.values.get("pending_gate") is None
            assert not result.snapshot.interrupts

            submit_reviews = result.reviews_for("submit_experiment_planning_report")
            assert len(submit_reviews) == 1
            assert submit_reviews[0]["decision"] == "deny"
            assert submit_reviews[0]["rule"] == "numerical_plan_reference"
            self.assert_deny_forbidden_tokens(submit_reviews[0]["reason"])

            bash_reviews = result.reviews_for("Bash")
            assert len(bash_reviews) == 1
            assert bash_reviews[0]["decision"] == "allow"

            payloads = result.tool_payloads()
            denied_payload = next(
                p for p in payloads if p.get("tool") == "submit_experiment_planning_report"
            )
            assert denied_payload["ok"] is False
            assert denied_payload["decision"] == "deny"
            assert denied_payload["review_result"] == "deny"
            assert denied_payload["error"]["code"] == "REVIEW_DENIED"
            assert denied_payload["error"]["retryable"] is False
            assert denied_payload["error"]["details"] == {
                "rule": "numerical_plan_reference",
                "review_code": "NUMERICAL_SOLVE_REQUIRED",
            }

            consumer = EventConsumer(group=f"test-201-{uuid4().hex[:6]}", client=object())
            for index, (sid, event_type, data) in enumerate(result.writer.events):
                if event_type not in {
                    SSEEventType.REVIEW_DECIDED,
                    SSEEventType.TOOL_CALL_STARTED,
                    SSEEventType.TOOL_CALL_COMPLETED,
                }:
                    continue
                event = SSEEvent(
                    id=f"evt-201-{index}",
                    type=event_type,
                    session_id=sid,
                    data=data,
                    created_at=datetime.now(UTC),
                )
                await sync_to_async(consumer.handle_event, thread_sensitive=True)(event)

            rows_list = await sync_to_async(
                lambda: list(ToolCallRow.objects.using("session").filter(session_id=session_id))
            )()
            rows = {row.tool_call_id: row for row in rows_list}
            assert rows["tc-bash-1"].review_result == "allow"
            assert rows["tc-submit-1"].review_result == "deny"
            assert rows["tc-submit-1"].status == "error"
        finally:
            if hasattr(settings, "RAW_ARCHIVE_STORE"):
                del settings.RAW_ARCHIVE_STORE

    @pytest.mark.parametrize(
        "scenario,expected_code",
        [
            ("parallel_solve", "NUMERICAL_PLAN_PARALLEL_SOLVE"),
            ("parallel_bash", "NUMERICAL_PLAN_PARALLEL_SOLVE"),
            ("parallel_submit", "NUMERICAL_PLAN_PARALLEL_SOLVE"),
            ("port_error", "NUMERICAL_SOLVE_RECORDS_UNAVAILABLE"),
            ("in_flight", "CITED_RUN_STILL_RUNNING"),
            ("cross_session_or_missing", "CITED_RUN_NOT_SUCCEEDED"),
            ("bash_ref", "CITED_RUN_NOT_SUCCEEDED"),
            ("empty_refs", "NUMERICAL_PLAN_REFERENCE_EMPTY"),
            ("run_id_mismatch", "CITED_RUN_ID_MISMATCH"),
        ],
    )
    async def test_graph_denial_scenarios(self, scenario: str, expected_code: str) -> None:
        support = ReviewGraphSessionRunner()
        solve_evidence = FormalSolveEvidence(
            confirmed_runs=({"tool_call_id": "tc-ok", "run_id": "run-ok", "params": {}},),
            in_flight_tool_call_ids=frozenset({"tc-inflight"}),
        )
        solve_source = FakeFormalSolveSource(solve_evidence)
        if scenario == "port_error":
            solve_source = FakeFormalSolveSource(error=RuntimeError("db down"))
        refs = [{"tool_call_id": "tc-ok", "run_id": "run-ok", "purpose": "依据"}]
        if scenario in ("parallel_solve", "parallel_bash", "parallel_submit"):
            other = {
                "parallel_solve": ("solve_model", {"code": "print(1)"}),
                "parallel_bash": ("Bash", {"command": "echo 1"}),
                "parallel_submit": (
                    "submit_experiment_planning_report",
                    GateFixtures().report_args(refs=refs),
                ),
            }[scenario]
            batches = [
                [
                    {"name": other[0], "args": other[1], "id": "tc-other"},
                    self.submit_call(refs, call_id="tc-sub-a"),
                ]
            ]
            expected_code = "NUMERICAL_PLAN_PARALLEL_SOLVE"
        elif scenario == "in_flight":
            refs = [{"tool_call_id": "tc-inflight", "run_id": "r", "purpose": "在途"}]
            batches = [[self.submit_call(refs, call_id="tc-sub-b")]]
        elif scenario == "cross_session_or_missing":
            refs = [{"tool_call_id": "tc-other-session", "run_id": "r", "purpose": "跨会话"}]
            batches = [[self.submit_call(refs, call_id="tc-sub-c")]]
        elif scenario == "bash_ref":
            refs = [{"tool_call_id": "tc-bash-old", "run_id": "r", "purpose": "草稿"}]
            batches = [[self.submit_call(refs, call_id="tc-sub-d")]]
        elif scenario == "empty_refs":
            batches = [[self.submit_call([], call_id="tc-sub-e")]]
        elif scenario == "run_id_mismatch":
            refs = [{"tool_call_id": "tc-ok", "run_id": "wrong", "purpose": "错号"}]
            batches = [[self.submit_call(refs, call_id="tc-sub-f")]]
        else:
            batches = [[self.submit_call(refs)]]

        result = await support.run(batches, solve_source=solve_source)
        assert result.spies["submit_experiment_planning_report"].calls == []
        assert result.snapshot.values.get("pending_gate") is None
        assert not result.snapshot.interrupts
        reviews = result.reviews_for("submit_experiment_planning_report")
        expected_count = 2 if scenario == "parallel_submit" else 1
        assert len(reviews) == expected_count
        assert all(r["decision"] == "deny" for r in reviews)
        assert all(r["rule"] == "numerical_plan_reference" for r in reviews)
        assert all(r["code"] == expected_code for r in reviews)
        for review in reviews:
            self.assert_deny_forbidden_tokens(review["reason"])
        submit_tcids = {r["tool_call_id"] for r in reviews}
        assert all(req.tool_call_id not in submit_tcids for req in result.classifier.calls)
        if scenario == "port_error":
            assert solve_source.calls

    async def test_pending_waits_merged_into_in_flight_ids(self) -> None:
        support = ReviewGraphSessionRunner()
        solve_source = FakeFormalSolveSource(
            FormalSolveEvidence(
                confirmed_runs=({"tool_call_id": "tc-bg", "run_id": "run-bg", "params": {}},)
            )
        )
        support.build(None, solve_source=solve_source)
        assert support.last_execution is not None
        coordinator = support.last_execution.review
        session_id = str(uuid4())
        tenant_id = str(uuid4())
        state = {
            "tenant_id": tenant_id,
            "user_id": str(uuid4()),
            "session_id": session_id,
            "request_id": "req-pw-1",
            "run_id": "run-pw-1",
            "active_skills": ["numerical_modeling"],
            "review_mode": ReviewMode.AUTO.value,
            "messages": [
                AIMessage(
                    content="",
                    tool_calls=[
                        self.submit_call([{"tool_call_id": "tc-bg", "run_id": "run-bg"}], "tc-pw-2")
                    ],
                )
            ],
            "pending_waits": [
                {
                    "operation_id": "op-1",
                    "tool_call_id": "tc-bg",
                    "tool_name": "solve_model",
                }
            ],
            "pending_review": None,
        }
        updates = await coordinator.auto_review(state)
        decision = updates["pending_review"]["decisions"][0]
        assert decision["decision"] == "deny"
        assert decision["code"] == "CITED_RUN_STILL_RUNNING"
        assert updates["pending_gate"] is None

    async def test_valid_evidence_non_deny_and_escalate_gate_integration_fixture(self) -> None:
        support = ReviewGraphSessionRunner()
        evidence = FormalSolveEvidence(
            confirmed_runs=({"tool_call_id": "tc-ok", "run_id": "run-ok", "params": {}},)
        )
        # Unmodified policy: rules放行 (not DENY).
        plain = await support.run(
            [[self.submit_call(call_id="tc-non-deny")]],
            solve_source=FakeFormalSolveSource(evidence),
        )
        assert plain.reviews_for("submit_experiment_planning_report")[0]["decision"] != "deny"
        assert (
            plain.reviews_for("submit_experiment_planning_report")[0]["rule"]
            != "numerical_plan_reference"
        )

        # Emulated consequential_publication ESCALATE (D6): non-DENY reaches human gate.
        escalate_policy = EscalateSubmitReviewPolicy(
            ReviewPolicy(
                DeterministicReviewRules.default(GateFixtures().skills(), GateFixtures().catalog())
            )
        )
        escalated = await support.run(
            [[self.submit_call(call_id="tc-escalate")]],
            solve_source=FakeFormalSolveSource(evidence),
            policy=escalate_policy,
        )
        assert escalated.spies["submit_experiment_planning_report"].calls == []
        assert escalated.snapshot.values.get("pending_gate") is not None
        assert escalated.snapshot.interrupts
        assert len(escalate_policy.escalate_calls) == 1
        reviews = escalated.reviews_for("submit_experiment_planning_report")
        assert reviews[0]["decision"] == "escalate"
        assert reviews[0]["rule"] == "consequential_publication"

        # DENY short-circuits before publication ESCALATE even when fixture would escalate.
        blocked = await support.run(
            [[self.submit_call(refs=[], call_id="tc-block-before-esc")]],
            solve_source=FakeFormalSolveSource(evidence),
            policy=EscalateSubmitReviewPolicy(
                ReviewPolicy(
                    DeterministicReviewRules.default(
                        GateFixtures().skills(), GateFixtures().catalog()
                    )
                ),
            ),
        )
        assert blocked.snapshot.values.get("pending_gate") is None
        assert not blocked.snapshot.interrupts
        assert blocked.reviews_for("submit_experiment_planning_report")[0]["rule"] == (
            "numerical_plan_reference"
        )

        # validate tool is neither gated by NumericalPlanReferenceRule nor escalated.
        validated = await support.run(
            [
                [
                    {
                        "name": "validate_experiment_planning_report",
                        "args": {"report": {"goal": "预检"}},
                        "id": "tc-validate-1",
                    }
                ]
            ],
            solve_source=FakeFormalSolveSource(),
        )
        assert validated.solve_source.calls == []
        assert (
            validated.reviews_for("validate_experiment_planning_report")[0]["decision"] == "allow"
        )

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

        fresh_solve2 = FakeFormalSolveSource(
            FormalSolveEvidence(confirmed_runs=({"tool_call_id": "t1", "run_id": "r1"},))
        )
        submit_only = await support.run(
            [[self.submit_call([{"tool_call_id": "t1", "run_id": "r1"}])]],
            team_source=fresh_team,
            solve_source=fresh_solve2,
        )
        assert (
            submit_only.reviews_for("submit_experiment_planning_report")[0]["decision"] == "allow"
        )
        assert fresh_team.calls == []
        assert len(fresh_solve2.calls) == 1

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
        assert bash_review["rule"] != "numerical_plan_reference"


class TestNumericalGatesHumanGate:
    def submit_call(self, refs: Any, call_id: str) -> dict[str, Any]:
        return {
            "name": "submit_experiment_planning_report",
            "args": GateFixtures().report_args(refs=refs),
            "id": call_id,
        }

    def policy(self) -> EscalateSubmitReviewPolicy:
        return EscalateSubmitReviewPolicy(
            ReviewPolicy(
                DeterministicReviewRules.default(GateFixtures().skills(), GateFixtures().catalog())
            )
        )

    async def test_edit_reevaluates_with_prefetch_and_executes_valid_args(self) -> None:
        support = ReviewGraphSessionRunner()
        evidence = FormalSolveEvidence(
            confirmed_runs=({"tool_call_id": "tc-ok", "run_id": "run-ok", "params": {}},)
        )
        solve_source = FakeFormalSolveSource(evidence)
        single_initial = await support.run(
            [[self.submit_call([{"tool_call_id": "tc-ok", "run_id": "run-ok"}], "tc-g-single")]],
            solve_source=solve_source,
            policy=self.policy(),
        )
        assert single_initial.snapshot.values.get("pending_gate") is not None
        assert single_initial.spies["submit_experiment_planning_report"].calls == []
        solve_calls_before = len(solve_source.calls)

        single_edit = await support.resume(
            single_initial,
            InterruptAction.EDIT,
            args=GateFixtures().report_args(refs=[{"tool_call_id": "tc-ok", "run_id": "run-ok"}]),
        )
        assert len(solve_source.calls) > solve_calls_before
        assert len(single_edit.spies["submit_experiment_planning_report"].calls) == 1
        assert single_edit.snapshot.values.get("pending_gate") is None
        assert not single_edit.snapshot.interrupts

        mismatch_initial = await support.run(
            [[self.submit_call([{"tool_call_id": "tc-ok", "run_id": "run-ok"}], "tc-g-mis")]],
            solve_source=solve_source,
            policy=self.policy(),
        )
        mismatch_edit = await support.resume(
            mismatch_initial,
            InterruptAction.EDIT,
            args=GateFixtures().report_args(
                refs=[{"tool_call_id": "tc-ok", "run_id": "wrong-run"}]
            ),
        )
        assert mismatch_edit.spies["submit_experiment_planning_report"].calls == []
        assert mismatch_edit.snapshot.values.get("pending_gate") is None
        denied = next(
            p
            for p in mismatch_edit.tool_payloads()
            if p.get("tool") == "submit_experiment_planning_report" and p.get("decision") == "deny"
        )
        assert denied["error"]["details"] == {
            "rule": "numerical_plan_reference",
            "review_code": "CITED_RUN_ID_MISMATCH",
        }

    async def test_single_edit_not_parallel_denied_and_bash_only_edit_denied(self) -> None:
        support = ReviewGraphSessionRunner()
        solve_source = FakeFormalSolveSource(
            FormalSolveEvidence(
                confirmed_runs=({"tool_call_id": "tc-ok", "run_id": "run-ok", "params": {}},)
            )
        )
        # Batch originally contains 2 escalated items; test via direct resolve_gate on
        # ReviewCoordinator so batch_tool_calls input isolation is observed directly.
        support.build(None, solve_source=solve_source)
        assert support.last_execution is not None
        coordinator = support.last_execution.review
        pending = {
            "decisions": [
                {
                    "tool_call_id": "tc-e1",
                    "tool_name": "submit_experiment_planning_report",
                    "mcp_server": "planning",
                    "args": GateFixtures().report_args(
                        refs=[{"tool_call_id": "tc-ok", "run_id": "run-ok"}]
                    ),
                    "decision": "escalate",
                    "review_result": "escalate",
                    "reason": "待确认",
                    "rule": "consequential_publication",
                    "code": "PUBLICATION_CONFIRMATION_REQUIRED",
                    "review_mode": "auto",
                },
                {
                    "tool_call_id": "tc-e2",
                    "tool_name": "submit_experiment_planning_report",
                    "mcp_server": "planning",
                    "args": GateFixtures().report_args(
                        refs=[{"tool_call_id": "tc-ok", "run_id": "run-ok"}]
                    ),
                    "decision": "escalate",
                    "review_result": "escalate",
                    "reason": "待确认",
                    "rule": "consequential_publication",
                    "code": "PUBLICATION_CONFIRMATION_REQUIRED",
                    "review_mode": "auto",
                },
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
                    "tc-e1": GateFixtures().report_args(
                        refs=[{"tool_call_id": "tc-ok", "run_id": "run-ok"}]
                    ),
                    "tc-e2": GateFixtures().report_args(
                        refs=[{"tool_call_id": "tc-ok", "run_id": "run-ok"}]
                    ),
                },
            },
        )
        decisions = updates["pending_review"]["decisions"]
        assert all(d["decision"] == "allow" for d in decisions)
        assert all(d["rule"] == "human_edit" for d in decisions)

        # Bash-only session: EDIT of an escalated submit must DENY via prefetch.
        support.build(None, solve_source=FakeFormalSolveSource(FormalSolveEvidence()))
        coordinator_bash = support.last_execution.review
        state_bash = dict(state, pending_review={"decisions": [dict(pending["decisions"][0])]})
        bash_updates = await coordinator_bash.resolve_gate(
            state_bash,
            {
                "action": InterruptAction.EDIT.value,
                "args": state_bash["pending_review"]["decisions"][0]["args"],
            },
        )
        assert bash_updates["pending_review"]["decisions"][0]["decision"] == "deny"
        assert bash_updates["pending_review"]["decisions"][0]["rule"] == (
            "numerical_plan_reference"
        )
        assert bash_updates["pending_review"]["decisions"][0]["code"] == "NUMERICAL_SOLVE_REQUIRED"

    async def test_confirm_does_not_rerun_rules_and_executes(self) -> None:
        support = ReviewGraphSessionRunner()
        solve_source = FakeFormalSolveSource(
            FormalSolveEvidence(confirmed_runs=({"tool_call_id": "tc-ok", "run_id": "run-ok"},))
        )
        initial = await support.run(
            [[self.submit_call([{"tool_call_id": "tc-ok", "run_id": "run-ok"}], "tc-confirm-1")]],
            solve_source=solve_source,
            policy=EscalateSubmitReviewPolicy(
                ReviewPolicy(
                    DeterministicReviewRules.default(
                        GateFixtures().skills(), GateFixtures().catalog()
                    )
                ),
            ),
        )
        # Change evidence so any rule re-run would DENY.
        solve_source.evidence = FormalSolveEvidence()
        confirmed = await support.resume(initial, InterruptAction.CONFIRM)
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

    async def test_no_solve_source_still_denies_submit_fail_closed(self) -> None:
        stack = self.stack()
        updates = await stack.review.auto_review(
            self.state(
                [
                    {
                        "name": "submit_experiment_planning_report",
                        "args": GateFixtures().report_args(
                            refs=[{"tool_call_id": "tc-x", "run_id": "run-x"}]
                        ),
                        "id": "tc-uninjected-submit",
                    }
                ]
            )
        )
        decision = updates["pending_review"]["decisions"][0]
        assert decision["decision"] == "deny"
        assert decision["rule"] == "numerical_plan_reference"
        assert updates["pending_gate"] is None
