from __future__ import annotations

import asyncio
import json
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import uvicorn
import yaml
from fastmcp import Client
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from planning.config import Settings as PlanningSettings
from planning.server import PlanningMcpServer, PlanningToolbox
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.artifacts import ArtifactPublisher
from runtime.app.gate.idempotency import InMemoryIdempotencyStore
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.mcp.client import McpServerConfig, McpTool, McpToolClient, McpToolRegistry
from runtime.app.review.classifier import ScriptedReviewClassifier
from runtime.app.review.model import ClassifierVerdict, ReviewContext, ReviewRequest
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.ports import FormalSolveEvidence
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    ArtifactCard,
    ArtifactType,
    ArtifactValidationState,
    DomainDeclarations,
    InterruptAction,
    InterruptResponse,
    ReviewDecision,
    ReviewMode,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEventType,
    ToolResultEnvelope,
    ValidationIssue,
    ValidationReport,
    ValidationScope,
    ValidationStatus,
)

MCP_SECRET = "issue200-mcp-secret-0123456789abcdef"
SUBMIT_REASON = (
    "提交实验规划报告会生成正式候选产物，自动核验不能替代独立人工确认，请核对报告依据与数值后再决定。"
)
REPORT_TOOLS = (
    "submit_experiment_planning_report",
    "validate_experiment_planning_report",
    "search_experiment_planning_reports",
)
BOUND_TOOLS = (
    "Bash",
    "solve_model",
    "get_run_result",
    "validate_experiment_planning_report",
    "search_experiment_planning_reports",
    "submit_experiment_planning_report",
)


class PlanningReportSamples:
    def report(self) -> dict[str, Any]:
        return {
            "goal": "在催化温度 300.5 K 下提高目标产物收率并保持稳定区间",
            "model_rationale": "基于当前会话正式数值求解结果拟合的热力学稳定模型。",
            "parameters": {"temp_k": 300.5},
            "quoted_metrics": [
                {
                    "name": "目标产物收率",
                    "metric_key": "yield_rate",
                    "value": 1.25,
                    "unit": "1",
                    "run_id": "run-1",
                    "tool_call_id": "tc-solve-1",
                }
            ],
            "run_refs": [
                {
                    "tool_call_id": "tc-solve-1",
                    "run_id": "run-1",
                    "purpose": "提供目标产物收率的正式求解实测值",
                }
            ],
            "objective_constraints": [
                {
                    "name": "目标产物收率下限",
                    "metric_key": "yield_rate",
                    "target": 1.2,
                    "tolerance": 0.1,
                }
            ],
            "sections": [
                {
                    "key": "procedure",
                    "title": "后续实验安排",
                    "content": "在 300.5 K 恒温条件下开展三组平行验证实验并记录收率。",
                }
            ],
        }

    async def fastmcp_tools(self) -> dict[str, Any]:
        settings = PlanningSettings(
            database_url="postgresql://u:p@127.0.0.1:57499/unused",
            internal_jwt_secret=MCP_SECRET,
            required_scope="mcp:planning",
        )
        mcp = PlanningMcpServer(settings, PlanningToolbox()).build()
        async with Client(mcp) as client:
            return {tool.name: tool for tool in await client.list_tools()}


_samples = PlanningReportSamples()


class LiveStarletteServer:
    """Runs one ASGI app in a daemon thread on an ephemeral loopback port."""

    def __init__(self, app: Any) -> None:
        self._app = app
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def start(self) -> None:
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        config = uvicorn.Config(self._app, log_level="error", lifespan="on")
        self._server = uvicorn.Server(config)
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._serve, args=(sock,), daemon=True)
        self._thread.start()
        for _ in range(500):
            if self._server.started:
                return
            time.sleep(0.01)
        raise RuntimeError("test ASGI server did not start")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=15)

    def _serve(self, sock: socket.socket) -> None:
        assert self._server is not None
        asyncio.run(self._server.serve(sockets=[sock]))


class TestPlanningReportCatalogContract:
    async def test_catalog_report_tools_match_fastmcp_schema_and_flags(self) -> None:
        fastmcp_tools = await PlanningReportSamples().fastmcp_tools()
        catalog = ToolCatalog.default()

        submit = catalog.get("submit_experiment_planning_report")
        assert submit is not None
        assert submit.mcp_server == "planning"
        assert submit.side_effecting is True
        assert submit.description == fastmcp_tools["submit_experiment_planning_report"].description
        assert submit.args_schema == fastmcp_tools["submit_experiment_planning_report"].input_schema
        assert submit.args_schema["required"] == ["report"]
        assert submit.args_schema["additionalProperties"] is False
        report_schema = submit.args_schema["properties"]["report"]
        assert report_schema["required"] == [
            "goal",
            "model_rationale",
            "quoted_metrics",
            "run_refs",
        ]
        assert report_schema["additionalProperties"] is False

        validate = catalog.get("validate_experiment_planning_report")
        assert validate is not None
        assert validate.mcp_server == "planning"
        assert validate.side_effecting is False
        assert (
            validate.description == fastmcp_tools["validate_experiment_planning_report"].description
        )
        assert (
            validate.args_schema
            == fastmcp_tools["validate_experiment_planning_report"].input_schema
        )
        assert validate.args_schema["required"] == ["report"]

        search = catalog.get("search_experiment_planning_reports")
        assert search is not None
        assert search.mcp_server == "planning"
        assert search.side_effecting is False
        assert search.description == fastmcp_tools["search_experiment_planning_reports"].description
        assert (
            search.args_schema == fastmcp_tools["search_experiment_planning_reports"].input_schema
        )
        assert not search.args_schema.get("required")
        assert set(search.args_schema["properties"]) == {
            "query",
            "limit",
            "offset",
            "artifact_id",
        }
        assert search.args_schema["properties"]["limit"]["default"] == 10
        assert search.args_schema["properties"]["offset"]["default"] == 0

    def test_get_validation_report_never_enters_catalog(self) -> None:
        catalog = ToolCatalog.default()
        assert catalog.get("get_validation_report") is None
        assert "get_validation_report" not in catalog.names()
        assert "cancel_job" not in catalog.names()

    async def test_registry_discover_exposes_only_catalogued_planning_tools(self) -> None:
        settings = PlanningSettings(
            database_url="postgresql://u:p@127.0.0.1:57499/unused",
            internal_jwt_secret=MCP_SECRET,
            required_scope="mcp:planning",
        )
        fastmcp_app = PlanningMcpServer(settings, PlanningToolbox()).build().http_app(path="/mcp")
        live = LiveStarletteServer(fastmcp_app)
        live.start()
        try:
            client = McpToolClient(
                McpServerConfig(
                    name="planning",
                    url=f"{live.base_url}/mcp",
                    scope="mcp:planning",
                ),
                MCP_SECRET,
            )
            tools = await McpToolRegistry([client], ToolCatalog.default()).discover()
            assert set(tools) == set(REPORT_TOOLS)
            assert "get_validation_report" not in tools
            assert tools["submit_experiment_planning_report"]._side_effecting is True
            assert tools["validate_experiment_planning_report"]._side_effecting is False
            assert tools["search_experiment_planning_reports"]._side_effecting is False
        finally:
            live.stop()


class SessionSolveEvidenceSource:
    """Static FormalSolveRecordSource double returning confirmed solve runs."""

    def __init__(self, runs: tuple[dict[str, Any], ...]) -> None:
        self._runs = runs

    async def fetch_solve_records(self, tenant_id: str, session_id: str) -> FormalSolveEvidence:
        return FormalSolveEvidence(confirmed_runs=self._runs)


class TestPlanningPublicationReviewPolicy:
    def make_policy(self) -> ReviewPolicy:
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        classifier = ScriptedReviewClassifier(
            {
                "validate_experiment_planning_report": ClassifierVerdict(
                    ReviewDecision.ALLOW, "只读预检自动放行"
                ),
                "search_experiment_planning_reports": ClassifierVerdict(
                    ReviewDecision.ALLOW, "只读检索自动放行"
                ),
            }
        )
        return ReviewPolicy(DeterministicReviewRules.default(skills, catalog), classifier)

    def context(
        self,
        active_skills: tuple[str, ...] = ("numerical_modeling",),
        allowed_tools: list[str] | None = None,
    ) -> ReviewContext:
        return ReviewContext(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            review_mode=ReviewMode.AUTO.value,
            active_skills=active_skills,
            allowed_tools=allowed_tools if allowed_tools is not None else list(BOUND_TOOLS),
            confirmed_solve_runs=tuple(dict(ref) for ref in _samples.report()["run_refs"]),
        )

    async def test_submit_escalates_with_chinese_consequential_reason(self) -> None:
        outcome = await self.make_policy().review(
            ReviewRequest(
                tool_call_id="call-submit-1",
                tool_name="submit_experiment_planning_report",
                args={"report": _samples.report()},
            ),
            self.context(),
        )
        assert outcome.decision == ReviewDecision.ESCALATE
        assert outcome.rule == "consequential_publication"
        assert outcome.code == "PUBLICATION_CONFIRMATION_REQUIRED"
        assert outcome.source == "rules"
        assert outcome.reason == SUBMIT_REASON
        assert re.search(r"[A-Za-z]", outcome.reason) is None

    async def test_existing_publication_reasons_unchanged(self) -> None:
        policy = self.make_policy()
        context = self.context(
            active_skills=tuple(s.id for s in SkillRegistry.default().all()),
            allowed_tools=[
                "validate_and_publish_formulation",
                "publish_ranked_candidates",
            ],
        )
        cases = {
            "validate_and_publish_formulation": {"components": [{"name": "树脂"}]},
            "publish_ranked_candidates": {"candidates": [], "criteria": {}},
        }
        for tool, args in cases.items():
            outcome = await policy.review(
                ReviewRequest(tool_call_id=f"call-{tool}", tool_name=tool, args=args),
                context,
            )
            assert outcome.decision == ReviewDecision.ESCALATE
            assert outcome.rule == "consequential_publication"
            assert outcome.reason == ("发布正式候选具有后果；确定性核验不能替代独立人工确认")

    async def test_validate_and_search_never_escalate_in_auto_mode(self) -> None:
        policy = self.make_policy()
        validate = await policy.review(
            ReviewRequest(
                tool_call_id="call-validate-1",
                tool_name="validate_experiment_planning_report",
                args={"report": _samples.report()},
            ),
            self.context(),
        )
        assert validate.decision == ReviewDecision.ALLOW
        assert validate.rule != "consequential_publication"

        search = await policy.review(
            ReviewRequest(
                tool_call_id="call-search-1",
                tool_name="search_experiment_planning_reports",
                args={"query": "催化温度", "limit": 5, "offset": 0},
            ),
            self.context(),
        )
        assert search.decision == ReviewDecision.ALLOW
        assert search.rule != "consequential_publication"

    async def test_get_validation_report_rejected_by_schema_rule(self) -> None:
        outcome = await self.make_policy().review(
            ReviewRequest(
                tool_call_id="call-get-val",
                tool_name="get_validation_report",
                args={"validation_id": str(uuid4())},
            ),
            self.context(),
        )
        assert outcome.decision == ReviewDecision.DENY


class TestPlanningArtifactPublisher:
    def report_model(self) -> dict[str, Any]:
        return _samples.report()

    def validation_report(
        self,
        payload: dict[str, Any],
        status: ValidationStatus = ValidationStatus.PASSED,
        *,
        bind_to: str | None = None,
    ) -> ValidationReport:
        report = ValidationReport(
            validation_id=str(uuid4()),
            domain="experiment_planning_report",
            status=status,
            scope=ValidationScope(
                domain="实验规划报告", covered=["引用来源"], limitations=["仅核验数值"]
            ),
            input=payload,
            input_hash=ValidationReport.canonical_hash(payload),
            rule_set_version="rules-v1",
            implementation_version="impl-v1",
            warnings=(
                [
                    ValidationIssue(
                        code="note",
                        kind="warning",
                        message="提示核对实验边界条件",
                        input_ref="sections",
                    )
                ]
                if status is ValidationStatus.PASSED_WITH_WARNINGS
                else []
            ),
        )
        if bind_to is not None:
            return report.bind_artifact(bind_to, payload)
        return report

    def verified_card(self, status: ValidationStatus = ValidationStatus.PASSED) -> ArtifactCard:
        payload = self.report_model()
        artifact_id = str(uuid4())
        bound = self.validation_report(payload, status, bind_to=artifact_id)
        return ArtifactCard(
            artifact_type=ArtifactType.EXPERIMENT_PLANNING_REPORT,
            title="实验规划报告：催化收率验证",
            summary="基于正式求解结果的实验规划",
            payload=payload,
            refs=["source-evidence-1", "source-evidence-2"],
            revision=4,
            artifact_id=UUID(artifact_id),
            validation=bound,
            validation_state=ArtifactValidationState.VERIFIED,
        )

    def test_verified_card_passthrough_keeps_every_field_identical(self) -> None:
        for status in (ValidationStatus.PASSED, ValidationStatus.PASSED_WITH_WARNINGS):
            card = self.verified_card(status)
            card_dict = card.model_dump(mode="json")
            envelope = {
                "ok": True,
                "published": True,
                "submission_id": str(uuid4()),
                "report_id": card_dict["artifact_id"],
                "validation": card_dict["validation"],
                "artifact_card": card_dict,
                "reason": "核验通过，已发布实验规划报告卡片",
            }
            published = ArtifactPublisher().publish(
                envelope,
                tenant_id="tenant-1",
                tool_call_id="tc-submit-1",
                previous_artifacts=[],
            )
            assert published.event is not None
            assert published.event.artifact_id == card_dict["artifact_id"]
            assert published.event.artifact_type == ArtifactType.EXPERIMENT_PLANNING_REPORT
            assert published.event.title == card.title
            assert published.event.summary == card.summary
            assert published.event.payload == card.payload
            assert published.event.refs == card.refs
            assert published.event.revision == card.revision == 4
            assert published.event.supersedes_artifact_id is None
            assert published.event.validation_state is ArtifactValidationState.VERIFIED
            assert published.event.validation is not None
            assert published.event.validation.model_dump(mode="json") == card_dict["validation"]
            assert published.payload["artifact_card"] == card_dict
            assert published.payload["published"] is True

    def test_published_false_or_missing_card_emits_no_event(self) -> None:
        payload = self.report_model()
        failed_report = self.validation_report(payload, ValidationStatus.FAILED)
        envelope = {
            "ok": True,
            "published": False,
            "submission_id": str(uuid4()),
            "report_id": None,
            "validation": failed_report.model_dump(mode="json"),
            "artifact_card": None,
            "reason": "报告引用的指标值与正式计算实测值不一致",
        }
        published = ArtifactPublisher().publish(
            envelope, tenant_id="tenant-1", tool_call_id="tc-failed"
        )
        assert published.event is None
        assert published.payload == envelope
        assert "artifact_card" in published.payload and published.payload["artifact_card"] is None

        verified_dict = self.verified_card().model_dump(mode="json")
        forged_false = {**envelope, "artifact_card": verified_dict}
        forged = ArtifactPublisher().publish(
            forged_false, tenant_id="tenant-1", tool_call_id="tc-forged-false"
        )
        assert forged.event is None

    def test_unverified_or_missing_validation_or_identity_never_mints_event(self) -> None:
        publisher = ArtifactPublisher()
        payload = self.report_model()

        no_validation = ArtifactCard(
            artifact_type=ArtifactType.EXPERIMENT_PLANNING_REPORT,
            title="未核验规划报告",
            summary="缺少核验报告",
            payload=payload,
            refs=[],
            revision=1,
            validation=None,
            validation_state=ArtifactValidationState.UNVERIFIED,
        )
        raw_no_validation = no_validation.model_dump(mode="json")
        result = publisher.publish(
            {"ok": True, "published": True, "artifact_card": raw_no_validation},
            tenant_id="tenant-1",
            tool_call_id="tc-no-val",
        )
        assert result.event is None
        assert result.payload["artifact_card"] == raw_no_validation

        failed_report = self.validation_report(payload, ValidationStatus.FAILED)
        failed_card = ArtifactCard(
            artifact_type=ArtifactType.EXPERIMENT_PLANNING_REPORT,
            title="未通过规划报告",
            summary="核验未通过",
            payload=payload,
            refs=[],
            revision=1,
            validation=failed_report,
            validation_state=ArtifactValidationState.FAILED,
        )
        raw_failed = failed_card.model_dump(mode="json")
        failed_result = publisher.publish(
            {"ok": True, "published": True, "artifact_card": raw_failed},
            tenant_id="tenant-1",
            tool_call_id="tc-unverified",
        )
        assert failed_result.event is None
        assert failed_result.payload["artifact_card"]["artifact_id"] is None
        assert failed_result.payload["artifact_card"] == raw_failed

        unbound_report = self.validation_report(payload, ValidationStatus.PASSED)
        no_identity = ArtifactCard(
            artifact_type=ArtifactType.EXPERIMENT_PLANNING_REPORT,
            title="缺少产物身份",
            summary="已核验但无权威身份",
            payload=payload,
            refs=[],
            revision=1,
            artifact_id=None,
            validation=unbound_report,
            validation_state=ArtifactValidationState.VERIFIED,
        )
        raw_no_identity = no_identity.model_dump(mode="json")
        identity_result = publisher.publish(
            {"ok": True, "published": True, "artifact_card": raw_no_identity},
            tenant_id="tenant-1",
            tool_call_id="tc-no-identity",
        )
        assert identity_result.event is None
        assert identity_result.payload["artifact_card"]["artifact_id"] is None

    def test_existing_artifact_types_keep_previous_branches(self) -> None:
        publisher = ArtifactPublisher()
        plan_card = {
            "artifact_type": "experiment_plan",
            "title": "常规实验方案",
            "summary": "普通方案卡片",
            "payload": {"goal": "测试"},
            "refs": ["tpl-1"],
            "revision": 1,
            "artifact_id": None,
        }
        plan_result = publisher.publish(
            {"ok": True, "artifact_card": plan_card},
            tenant_id="tenant-1",
            tool_call_id="tc-plan",
        )
        assert plan_result.event is not None
        minted_id = plan_result.payload["artifact_card"]["artifact_id"]
        assert minted_id and plan_result.event.artifact_id == minted_id
        assert plan_result.event.refs == [minted_id, "tpl-1"]
        assert plan_result.event.revision == 1

        failed_report = self.validation_report(
            self.report_model(), ValidationStatus.FAILED
        ).model_dump(mode="json")
        candidate_card = {
            "artifact_type": "formulation_candidates",
            "title": "探索记录：未通过",
            "summary": "仅供修正",
            "payload": failed_report["input"],
            "refs": [],
            "artifact_id": None,
            "validation": failed_report,
            "validation_state": "failed",
        }
        candidate_result = publisher.publish(
            {"ok": True, "artifact_card": candidate_card},
            tenant_id="tenant-1",
            tool_call_id="tc-form-failed",
        )
        assert candidate_result.event is not None
        assert candidate_result.event.validation_state == ArtifactValidationState.FAILED
        assert candidate_result.payload["artifact_card"]["artifact_id"] is not None


class TestNumericalModelingSkillContract:
    def make_rules_policy(self) -> ReviewPolicy:
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        return ReviewPolicy(DeterministicReviewRules.default(skills, catalog))

    def skill(self) -> Any:
        skill = SkillRegistry.default().get("numerical_modeling")
        assert skill is not None
        return skill

    def test_bound_tools_exactly_six_and_validate_against_catalog(self) -> None:
        skill = self.skill()
        assert skill.bound_tools == BOUND_TOOLS
        SkillRegistry.default().validate_bound_tools(ToolCatalog.default())

        skill_file = (
            Path(__file__).resolve().parents[1]
            / "runtime"
            / "app"
            / "skills"
            / "skills"
            / "numerical_modeling"
            / "SKILL.md"
        )
        text = skill_file.read_text(encoding="utf-8")
        metadata = yaml.safe_load(text.split("---", 2)[1])
        assert set(metadata) == {
            "name",
            "description",
            "bound_tools",
            "input_conventions",
            "output_conventions",
        }
        assert metadata["name"] == "数值建模与实验规划"
        assert metadata["bound_tools"] == list(BOUND_TOOLS)

    async def test_capability_whitelist_matches_bound_tools_and_publication_gate(self) -> None:
        policy = self.make_rules_policy()
        no_skill = ReviewContext(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            review_mode=ReviewMode.AUTO.value,
            active_skills=(),
        )
        for name, args in (
            ("validate_experiment_planning_report", {"report": _samples.report()}),
            ("search_experiment_planning_reports", {}),
        ):
            denied = await policy.review(
                ReviewRequest(tool_call_id=f"tc-deny-{name}", tool_name=name, args=args),
                no_skill,
            )
            assert denied.decision == ReviewDecision.DENY
            assert denied.rule == "capability_whitelist"

        with_skill = ReviewContext(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            review_mode=ReviewMode.AUTO.value,
            active_skills=("numerical_modeling",),
            confirmed_solve_runs=tuple(dict(ref) for ref in _samples.report()["run_refs"]),
        )
        for name, args in (
            ("validate_experiment_planning_report", {"report": _samples.report()}),
            ("search_experiment_planning_reports", {}),
        ):
            allowed = await policy.review(
                ReviewRequest(tool_call_id=f"tc-allow-{name}", tool_name=name, args=args),
                with_skill,
            )
            assert allowed.decision == ReviewDecision.ALLOW
            assert allowed.rule != "consequential_publication"

        submit = await policy.review(
            ReviewRequest(
                tool_call_id="tc-submit-whitelist",
                tool_name="submit_experiment_planning_report",
                args={"report": _samples.report()},
            ),
            with_skill,
        )
        assert submit.decision == ReviewDecision.ESCALATE
        assert submit.rule == "consequential_publication"

        teammate_scope = ReviewContext(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            review_mode=ReviewMode.AUTO.value,
            active_skills=("numerical_modeling",),
            actor_kind="teammate",
            allowed_tools=["search_experiment_planning_reports", "get_run_result"],
        )
        teammate_search = await policy.review(
            ReviewRequest(
                tool_call_id="tc-mate-search",
                tool_name="search_experiment_planning_reports",
                args={},
            ),
            teammate_scope,
        )
        assert teammate_search.decision == ReviewDecision.ALLOW
        teammate_submit = await policy.review(
            ReviewRequest(
                tool_call_id="tc-mate-submit",
                tool_name="submit_experiment_planning_report",
                args={"report": _samples.report()},
            ),
            teammate_scope,
        )
        assert teammate_submit.decision == ReviewDecision.DENY
        assert teammate_submit.rule == "teammate_tool_scope"

    def test_skill_workflow_covers_search_smoke_solve_validate_and_separate_submit(self) -> None:
        skill = self.skill()
        text = skill.instructions
        for tool in BOUND_TOOLS:
            assert tool in text
        for phrase in (
            "search_experiment_planning_reports",
            "walltime_seconds",
            "run_refs",
            "tool_call_id",
            "run_id",
            "单独一轮",
            "人工确认",
            "预检",
            "探索",
            "唤醒",
            "run_status",
        ):
            assert phrase in text
        assert "历史" in text and "不能作为本次" in text
        assert "submit_experiment_planning_report" in skill.input_conventions
        assert "validate_experiment_planning_report" in skill.input_conventions
        assert (
            "artifact_card" in skill.output_conventions or "published" in skill.output_conventions
        )


class RecordingEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id: Any, event_type: SSEEventType, data: dict[str, Any]) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))

    def of_type(self, event_type: SSEEventType) -> list[dict[str, Any]]:
        return [data for _sid, kind, data in self.events if kind == event_type]


class SpyMcpTransport:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __aenter__(self) -> SpyMcpTransport:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def call_tool_mcp(self, name: str, args: dict[str, Any]) -> Any:
        self.calls.append((name, dict(args)))
        item = (
            self.responses.pop(0)
            if self.responses
            else ToolResultEnvelope.wrap({"ok": True, "items": [], "total": 0}).model_dump(
                mode="json"
            )
        )
        return SimpleNamespace(
            is_error=False,
            structured_content=item,
            meta=None,
            content=[SimpleNamespace(text=json.dumps(item, ensure_ascii=False))],
        )


class SpyMcpClientFactory:
    def __init__(self, transport: SpyMcpTransport) -> None:
        self.transport = transport

    def __call__(self, server: McpServerConfig, token: str) -> SpyMcpTransport:
        return self.transport


class TestPlanningPublicationGateGraph:
    def build(
        self,
        tool_calls: list[dict[str, Any]],
        transport: SpyMcpTransport,
        followup_text: str = "已完成处理",
    ) -> tuple[Any, RecordingEventWriter, RunOrchestrator, dict[str, Any]]:
        turns: list[AIMessage] = [AIMessage(content="", tool_calls=tool_calls)]
        if followup_text:
            turns.append(AIMessage(content=followup_text))
        model = ScriptedToolModel(turns=turns)
        client = McpToolClient(
            McpServerConfig(
                name="planning",
                url="http://127.0.0.1:1/mcp",
                scope="mcp:planning",
            ),
            MCP_SECRET,
            client_factory=SpyMcpClientFactory(transport),
        )
        tools = {
            name: McpTool(
                client,
                name,
                side_effecting=name == "submit_experiment_planning_report",
            )
            for name in REPORT_TOOLS
        }
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog))
        events = RecordingEventWriter()
        graph = ReActGraph(
            model,
            tools=tools,
            checkpointer=InMemorySaver(),
            policy=policy,
            skills=skills,
            catalog=catalog,
            events=events,
            archive=InMemoryArchiveRecorder(),
            formal_solve_source=SessionSolveEvidenceSource(
                tuple(dict(ref) for ref in _samples.report()["run_refs"])
            ),
        ).compile()
        orchestrator = RunOrchestrator(
            graph, events, idempotency=InMemoryIdempotencyStore(), skills=skills
        )
        return graph, events, orchestrator, transport.calls

    def run_request(self) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "请提交实验规划报告"}]
            ),
            request_id="req-issue-200",
            review_mode=ReviewMode.AUTO,
            active_skills=["numerical_modeling"],
            role="researcher",
        )

    def resume_request(
        self,
        request: RuntimeRunRequest,
        interrupt_id: str,
        action: InterruptAction,
        args: dict[str, Any] | None = None,
        key: str = "resume-key-1",
    ) -> RuntimeResumeRequest:
        return RuntimeResumeRequest(
            session_id=request.session_id,
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            interrupt_id=interrupt_id,
            idempotency_key=key,
            response=InterruptResponse(action=action, args=args),
            request_id="req-resume-200",
        )

    def verified_submit_envelope(self) -> dict[str, Any]:
        publisher_tests = TestPlanningArtifactPublisher()
        card = publisher_tests.verified_card()
        card_dict = card.model_dump(mode="json")
        data = {
            "ok": True,
            "published": True,
            "submission_id": str(uuid4()),
            "report_id": card_dict["artifact_id"],
            "validation": card_dict["validation"],
            "artifact_card": card_dict,
            "reason": "核验通过，已发布实验规划报告卡片",
        }
        return DomainDeclarations().validation(data).model_dump(mode="json")

    async def test_submit_interrupts_with_zero_mcp_calls_and_confirm_calls_once(self) -> None:
        report = _samples.report()
        envelope = self.verified_submit_envelope()
        transport = SpyMcpTransport([envelope])
        _graph, events, orchestrator, calls = self.build(
            [
                {
                    "name": "submit_experiment_planning_report",
                    "args": {"report": report},
                    "id": "tc-gate-confirm",
                }
            ],
            transport,
        )
        request = self.run_request()
        await orchestrator.run(request, "run-gate-1")

        assert calls == []
        assert events.of_type(SSEEventType.ARTIFACT_CREATED) == []
        interrupts = events.of_type(SSEEventType.INTERRUPT_REQUESTED)
        assert len(interrupts) == 1
        review = interrupts[0]["reviews"][0]
        assert review["reason"] == SUBMIT_REASON
        decided = events.of_type(SSEEventType.REVIEW_DECIDED)[-1]
        assert decided["rule"] == "consequential_publication"
        assert decided["decision"] == "escalate"
        interrupt_id = interrupts[0]["interrupt_id"]

        await orchestrator.resume(
            self.resume_request(
                request, interrupt_id, InterruptAction.CONFIRM, key="resume-confirm-1"
            ),
            "run-gate-1-resume",
        )

        submit_calls = [c for c in calls if c[0] == "submit_experiment_planning_report"]
        assert len(submit_calls) == 1
        sent_args = submit_calls[0][1]
        assert sent_args["report"] == report
        assert sent_args["tool_call_id"] == "tc-gate-confirm"
        assert sent_args["operation_id"] == f"{request.session_id}:tc-gate-confirm"

        card_dict = envelope["data"]["artifact_card"]
        created = events.of_type(SSEEventType.ARTIFACT_CREATED)
        assert len(created) == 1
        assert created[0]["artifact_id"] == card_dict["artifact_id"]
        assert created[0]["payload"] == card_dict["payload"]
        assert created[0]["refs"] == card_dict["refs"]
        assert created[0]["revision"] == card_dict["revision"]
        assert created[0]["validation"] == card_dict["validation"]

    async def test_reject_never_calls_planning_submit(self) -> None:
        report = _samples.report()
        transport = SpyMcpTransport([self.verified_submit_envelope()])
        _graph, events, orchestrator, calls = self.build(
            [
                {
                    "name": "submit_experiment_planning_report",
                    "args": {"report": report},
                    "id": "tc-gate-reject",
                }
            ],
            transport,
        )
        request = self.run_request()
        await orchestrator.run(request, "run-gate-rej")
        interrupt_id = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["interrupt_id"]
        assert calls == []

        await orchestrator.resume(
            self.resume_request(
                request, interrupt_id, InterruptAction.REJECT, key="resume-reject-1"
            ),
            "run-gate-rej-resume",
        )

        assert calls == []
        assert events.of_type(SSEEventType.ARTIFACT_CREATED) == []
        resolved = events.of_type(SSEEventType.INTERRUPT_RESOLVED)[-1]
        assert resolved["action"] == "reject"
        assert resolved["decisions"][0]["decision"] == "deny"
        assert resolved["decisions"][0]["rule"] == "human_reject"

    async def test_edit_invalid_args_denied_without_calling_submit(self) -> None:
        transport = SpyMcpTransport([self.verified_submit_envelope()])
        _graph, events, orchestrator, calls = self.build(
            [
                {
                    "name": "submit_experiment_planning_report",
                    "args": {"report": _samples.report()},
                    "id": "tc-gate-edit-bad",
                }
            ],
            transport,
        )
        request = self.run_request()
        await orchestrator.run(request, "run-gate-edit-bad")
        interrupt_id = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["interrupt_id"]

        bad_report = _samples.report()
        bad_report["quoted_metrics"] = []
        await orchestrator.resume(
            self.resume_request(
                request,
                interrupt_id,
                InterruptAction.EDIT,
                args={"report": bad_report},
                key="resume-edit-bad",
            ),
            "run-gate-edit-bad-resume",
        )

        assert calls == []
        assert events.of_type(SSEEventType.ARTIFACT_CREATED) == []
        resolved = events.of_type(SSEEventType.INTERRUPT_RESOLVED)[-1]
        assert resolved["action"] == "edit"
        assert resolved["decisions"][0]["decision"] == "deny"
        assert resolved["decisions"][0]["rule"] == "argument_schema"

    async def test_edit_valid_args_reevaluates_and_calls_with_edited_report(self) -> None:
        envelope = self.verified_submit_envelope()
        transport = SpyMcpTransport([envelope])
        _graph, events, orchestrator, calls = self.build(
            [
                {
                    "name": "submit_experiment_planning_report",
                    "args": {"report": _samples.report()},
                    "id": "tc-gate-edit-ok",
                }
            ],
            transport,
        )
        request = self.run_request()
        await orchestrator.run(request, "run-gate-edit-ok")
        interrupt_id = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["interrupt_id"]
        assert calls == []

        edited_report = _samples.report()
        edited_report["goal"] = "经用户修改后的催化收率验证目标"
        await orchestrator.resume(
            self.resume_request(
                request,
                interrupt_id,
                InterruptAction.EDIT,
                args={"report": edited_report},
                key="resume-edit-ok",
            ),
            "run-gate-edit-ok-resume",
        )

        assert len(calls) == 1
        assert calls[0][1]["report"]["goal"] == "经用户修改后的催化收率验证目标"
        resolved = events.of_type(SSEEventType.INTERRUPT_RESOLVED)[-1]
        assert resolved["action"] == "edit"
        assert resolved["decisions"][0]["decision"] == "allow"
        assert resolved["decisions"][0]["rule"] == "human_edit"
        assert len(events.of_type(SSEEventType.ARTIFACT_CREATED)) == 1

    async def test_validate_and_search_run_in_graph_without_escalation(self) -> None:
        validate_data = {
            "ok": True,
            "submission_id": str(uuid4()),
            "validation": TestPlanningArtifactPublisher()
            .validation_report(_samples.report(), ValidationStatus.PASSED)
            .model_dump(mode="json"),
            "reason": "预检通过，未发布正式产物",
        }
        transport = SpyMcpTransport(
            [
                DomainDeclarations().validation(validate_data).model_dump(mode="json"),
                ToolResultEnvelope.wrap({"ok": True, "items": [], "total": 0}).model_dump(
                    mode="json"
                ),
            ]
        )
        _graph, events, orchestrator, calls = self.build(
            [
                {
                    "name": "validate_experiment_planning_report",
                    "args": {"report": _samples.report()},
                    "id": "tc-graph-validate",
                },
                {
                    "name": "search_experiment_planning_reports",
                    "args": {"query": "催化", "limit": 5},
                    "id": "tc-graph-search",
                },
            ],
            transport,
        )
        await orchestrator.run(self.run_request(), "run-validate-search")

        assert [name for name, _args in calls] == [
            "validate_experiment_planning_report",
            "search_experiment_planning_reports",
        ]
        assert events.of_type(SSEEventType.INTERRUPT_REQUESTED) == []
        assert events.of_type(SSEEventType.ARTIFACT_CREATED) == []
        decisions = events.of_type(SSEEventType.REVIEW_DECIDED)
        assert len(decisions) == 2
        for item in decisions:
            assert item["decision"] == "allow"
            assert item["rule"] != "consequential_publication"
