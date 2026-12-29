from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from langchain_core.messages import AIMessage
from presentation_test_support import (
    FailingSourceToolResultReader,
    StaticSourceToolResultReader,
)
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.authoritative_records import ArchiveListSourceToolResultReader
from runtime.app.interface_library import InterfaceLibrary
from runtime.app.presentation import (
    PRESENTATION_FILTER_MARKER,
    PresentationContext,
    PresentationOutcome,
)
from runtime.app.presentation.classifier import LlmPresentationClassifier
from runtime.app.presentation.model import SourceToolResult
from runtime.app.presentation_rules import PresentationRulesConfigLoader
from runtime.app.presentation_runtime import PresentationGateFactory
from runtime.app.review.model import ReviewContext, ReviewRequest
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_SCHEMA_VERSION,
    INTERFACE_TOOL_NAME,
    PresentationDecision,
    ReviewDecision,
    ReviewMode,
)


class PlanningReportFixture:
    def report_payload(self) -> dict[str, Any]:
        return {
            "goal": "在目标温度窗口内最大化产物收率",
            "model_rationale": "基于当前会话正式数值求解建立的反应动力学模型",
            "parameters": {"temperature_c": 320.5},
            "quoted_metrics": [
                {
                    "name": "目标产物收率",
                    "metric_key": "yield_rate",
                    "value": 0.873,
                    "unit": "1",
                    "run_id": "run-9001",
                    "tool_call_id": "tc-solve-9001",
                }
            ],
            "objective_constraints": [
                {"name": "收率下限", "metric_key": "yield_rate", "target": 0.85, "tolerance": 0.02}
            ],
            "sections": [
                {"key": "plan", "title": "验证安排", "content": "开展三组平行实验验证模型预测"}
            ],
            "run_refs": [
                {
                    "tool_call_id": "tc-solve-9001",
                    "run_id": "run-9001",
                    "purpose": "提供目标产物收率的正式求解值",
                }
            ],
        }

    def card(self, artifact_id: str = "019b0000-0000-7000-8000-00000000ab01") -> dict[str, Any]:
        return {
            "artifact_id": artifact_id,
            "artifact_type": "experiment_planning_report",
            "title": "实验规划报告：收率窗口验证",
            "summary": "已核对正式求解结果的实验规划报告",
            "status": "pending_review",
            "revision": 1,
            "validation_state": "verified",
            "payload": self.report_payload(),
        }

    def submit_output(self, published: bool = True) -> dict[str, Any]:
        return {
            "ok": True,
            "data": {
                "published": published,
                "artifact_card": self.card() if published else None,
                "report_id": "rep-1" if published else None,
                "reason": "发布成功" if published else "核验未通过，未发布正式产物",
            },
        }

    def descriptor(
        self,
        program: str | None = None,
        source_tool_call_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "schema_version": INTERFACE_SCHEMA_VERSION,
            "kind": INTERFACE_KIND,
            "library": INTERFACE_LIBRARY,
            "library_version": INTERFACE_LIBRARY_VERSION,
            "program": program
            or (
                "root = Col([title, table])\n"
                'title = Title("实验规划数据")\n'
                'table = Table(["指标", "数值"], [["目标产物收率", 0.873]])'
            ),
            "source_tool_call_ids": (
                source_tool_call_ids if source_tool_call_ids is not None else ["tc-submit-1"]
            ),
        }

    async def append_tool_result(
        self,
        archive: InMemoryArchiveRecorder,
        state: dict[str, Any],
        tool_call_id: str,
        tool_name: str,
        *,
        output: Any = None,
        status: str = "success",
        tenant_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        scope = dict(state)
        if tenant_id is not None:
            scope["tenant_id"] = tenant_id
        if session_id is not None:
            scope["session_id"] = session_id
        await ArchiveCapture(archive).append(
            scope,
            "tool.result",
            {
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "status": status,
                "output": self.submit_output() if output is None else output,
            },
            correlation_id=tool_call_id,
        )


class CapturingGateClassifier:
    def __init__(self, decision: PresentationDecision = PresentationDecision.ALLOW) -> None:
        self.outcome = PresentationOutcome(
            decision=decision,
            reason="数据正文与权威产物一致",
            rule_tier="allow" if decision is PresentationDecision.ALLOW else "hard_deny",
        )
        self.contexts: list[PresentationContext] = []

    async def classify(self, descriptor: Any, context: PresentationContext) -> PresentationOutcome:
        self.contexts.append(context)
        return self.outcome


class TestPlanningReportPromptAndSkillSync:
    def test_catalog_generate_interface_description_covers_planning_report_boundary(self) -> None:
        catalog = ToolCatalog.default()
        tool = catalog.get(INTERFACE_TOOL_NAME)
        desc = tool.description
        assert "实验规划报告" in desc
        assert "submit_experiment_planning_report" in desc
        assert "published=true" in desc
        assert "source_tool_call_ids" in desc
        assert "单独一步" in desc or "单独一轮" in desc
        for native_word in ("核验", "导出"):
            assert native_word in desc
        assert len(desc) < 450
        assert "自由视图" not in desc and "dataRef" not in desc

        props = tool.args_schema["properties"]["descriptor"]["properties"]
        assert tool.args_schema["additionalProperties"] is False
        assert props["source_tool_call_ids"]["type"] == "array"
        assert props["source_tool_call_ids"]["items"] == {"type": "string"}
        assert "surface" not in props

        # Publication tool schema stays aligned with the domain catalog and FastMCP tests.
        submit = catalog.get("submit_experiment_planning_report")
        assert submit.side_effecting is True
        assert submit.args_schema["required"] == ["report"]
        assert submit.args_schema["additionalProperties"] is False

    def test_main_prompt_and_interface_library_prompt_include_report_routing(self) -> None:
        skills = SkillRegistry.default()
        library_prompt = InterfaceLibrary().load().system_prompt
        prompt = AgentPromptBuilder(skills, library_prompt).build(
            {"stage": None, "active_skills": ["numerical_modeling"]}
        )
        section = prompt.split("## 生成界面", 1)[1].split("\n## ", 1)[0]
        assert len(section) < 1_200

        for marker in (
            "实验规划报告",
            "submit_experiment_planning_report",
            "published=true",
            "后续单独一步",
            "source_tool_call_ids",
            "tool_call_id",
            "solve_model",
            "validate_experiment_planning_report",
            "核验结论",
            "导出",
            "published=false",
        ):
            assert marker in section, marker
            assert marker in library_prompt, marker

        for text in (section, library_prompt):
            for retired in ("HtmlView", "dataRef", "自由视图", "__SEXTANS_DATA__"):
                assert retired not in text

    def test_skill_instructions_cover_separate_generate_call_without_binding_tool(self) -> None:
        skill = SkillRegistry.default().get("numerical_modeling")
        assert skill is not None
        assert "generate_interface" not in skill.bound_tools
        assert len(skill.bound_tools) == 6

        skill_path = (
            Path(__file__).resolve().parents[1]
            / "runtime"
            / "app"
            / "skills"
            / "skills"
            / "numerical_modeling"
            / "SKILL.md"
        )
        metadata = yaml.safe_load(skill_path.read_text(encoding="utf-8").split("---", 2)[1])
        assert metadata["bound_tools"] == list(skill.bound_tools)
        assert "generate_interface" not in metadata["bound_tools"]

        instructions = skill.instructions
        for marker in (
            "generate_interface",
            "实验规划报告",
            "published=true",
            "后续单独一步",
            "source_tool_call_ids",
            "tool_call_id",
            "submit_experiment_planning_report",
            "solve_model",
            "validate_experiment_planning_report",
            "核验结论",
            "导出",
        ):
            assert marker in instructions, marker
        assert "数据正文" in instructions
        assert (
            "artifact_card" in skill.output_conventions or "published" in skill.output_conventions
        )

    async def test_review_gates_allow_separate_generate_and_block_parallel_submit(self) -> None:
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog))
        context = ReviewContext(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            active_skills=("numerical_modeling",),
            review_mode=ReviewMode.AUTO.value,
            confirmed_solve_runs=({"run_id": "run-9001", "tool_call_id": "tc-solve-9001"},),
        )
        report = {
            "goal": "验证目标收率",
            "model_rationale": "正式求解模型",
            "quoted_metrics": [
                {
                    "name": "收率",
                    "metric_key": "yield_rate",
                    "value": 0.873,
                    "unit": "1",
                    "run_id": "run-9001",
                    "tool_call_id": "tc-solve-9001",
                }
            ],
            "run_refs": [
                {"tool_call_id": "tc-solve-9001", "run_id": "run-9001", "purpose": "依据"}
            ],
        }

        separate = await policy.review(
            ReviewRequest(
                tool_call_id="tc-iface-sep",
                tool_name=INTERFACE_TOOL_NAME,
                args={"descriptor": PlanningReportFixture().descriptor()},
            ),
            context,
        )
        assert separate.decision is not ReviewDecision.DENY

        # Parallel submit + generate_interface in one batch is still rejected by #201 gate.
        parallel_context = ReviewContext(
            **{
                **context.__dict__,
                "batch_tool_calls": (
                    {
                        "tool_call_id": "tc-submit-par",
                        "tool_name": "submit_experiment_planning_report",
                    },
                    {"tool_call_id": "tc-iface-par", "tool_name": INTERFACE_TOOL_NAME},
                ),
            }
        )
        parallel_submit = await policy.review(
            ReviewRequest(
                tool_call_id="tc-submit-par",
                tool_name="submit_experiment_planning_report",
                args={"report": report},
            ),
            parallel_context,
        )
        assert parallel_submit.decision is ReviewDecision.DENY
        assert parallel_submit.code == "NUMERICAL_PLAN_PARALLEL_SOLVE"

        # Consequential publication manual gate for submit itself stays intact.
        solo_submit = await policy.review(
            ReviewRequest(
                tool_call_id="tc-submit-solo",
                tool_name="submit_experiment_planning_report",
                args={"report": report},
            ),
            ReviewContext(
                **{
                    **context.__dict__,
                    "batch_tool_calls": (
                        {
                            "tool_call_id": "tc-submit-solo",
                            "tool_name": "submit_experiment_planning_report",
                        },
                    ),
                }
            ),
        )
        assert solo_submit.decision is ReviewDecision.ESCALATE
        assert solo_submit.rule == "consequential_publication"

    def test_presentation_rules_cover_report_hard_deny_native_boundary_and_allow(self) -> None:
        rules = PresentationRulesConfigLoader().load()
        assert rules.version != "sextans-presentation-rules-2026-12-29.v4"
        assert rules.version.startswith("sextans-presentation-rules-")

        hard = "\n".join(rules.hard_deny)
        assert "实验规划报告" in hard
        assert "published" in hard or "发布状态" in hard
        assert "artifact_card" in hard
        assert "核验结论" in hard
        assert "导出" in hard
        assert "用户意图" in hard

        allow = "\n".join(rules.allow)
        assert "实验规划报告" in allow
        assert "submit_experiment_planning_report" in allow
        assert "source_tool_call_ids" in allow

        for line in (*rules.hard_deny, *rules.soft_deny, *rules.allow):
            assert "自由视图" not in line and "dataRef" not in line

    def test_classifier_prompt_covers_report_fidelity_and_native_boundary(self) -> None:
        prompt = LlmPresentationClassifier.SYSTEM_PROMPT
        assert "实验规划报告" in prompt
        assert "published" in prompt
        assert "核验结论" in prompt or "导出" in prompt
        for retired in ("自由视图", "dataRef", "HtmlView"):
            assert retired not in prompt


class ScriptedReportClassifierChat:
    def __init__(self, review_content: str) -> None:
        self.review_content = review_content
        self.received: list[list[Any]] = []

    async def ainvoke(self, messages: list[Any]) -> AIMessage:
        self.received.append(messages)
        if messages and PRESENTATION_FILTER_MARKER in str(messages[0].content):
            return AIMessage(content="yes")
        return AIMessage(content=self.review_content)


class TestPlanningReportSourceBindingAndGate:
    def make_gate(
        self,
        reader: Any,
        classifier: Any = None,
        rules_config: Any = None,
    ) -> Any:
        return PresentationGateFactory.default().build(
            classifier=classifier,
            source_reader=reader,
            rules_config=rules_config,
        )

    def context(self, tenant_id: str, session_id: str) -> PresentationContext:
        return PresentationContext(tenant_id=tenant_id, user_id=str(uuid4()), session_id=session_id)

    async def test_archived_published_submit_result_feeds_classifier_and_audit(self) -> None:
        fixture = PlanningReportFixture()
        archive = InMemoryArchiveRecorder()
        tenant_id = str(uuid4())
        session_id = str(uuid4())
        state = {
            "tenant_id": tenant_id,
            "user_id": str(uuid4()),
            "session_id": session_id,
            "run_id": "run-1",
        }
        await fixture.append_tool_result(
            archive, state, "tc-submit-1", "submit_experiment_planning_report"
        )
        # Also archive solve and validate results; gate reads only annotated submit id.
        await fixture.append_tool_result(
            archive, state, "tc-solve-9001", "solve_model", output={"run_status": "succeeded"}
        )
        reader = ArchiveListSourceToolResultReader(archive, ToolCatalog.default())
        classifier = CapturingGateClassifier()
        gate = self.make_gate(reader, classifier=classifier)

        args = {"descriptor": fixture.descriptor(source_tool_call_ids=["tc-submit-1"])}
        ctx = self.context(tenant_id, session_id)
        _descriptor, outcome = await gate.review(args, ctx)

        assert outcome.decision is PresentationDecision.ALLOW
        assert outcome.source_tool_call_ids == ("tc-submit-1",)
        assert outcome.rules_version == PresentationRulesConfigLoader().load().version
        assert len(classifier.contexts) == 1
        evidence = classifier.contexts[0].source_results
        assert len(evidence) == 1
        assert evidence[0].tool_call_id == "tc-submit-1"
        assert evidence[0].tool_name == "submit_experiment_planning_report"
        assert evidence[0].usable
        assert evidence[0].output["data"]["published"] is True
        assert evidence[0].output["data"]["artifact_card"]["payload"]["quoted_metrics"][0][
            "value"
        ] == (0.873)

        # Recheck after manual confirmation passes deterministic source checks without classifier.
        classifier.contexts.clear()
        _recheck_desc, recheck_outcome = await gate.recheck(args, ctx)
        assert recheck_outcome is None
        assert classifier.contexts == []

    @pytest.mark.parametrize(
        ("source_setup", "expected_code"),
        [
            ("missing_submit", "SOURCE_RECORD_MISSING"),
            ("non_mcp_interface_tool", "SOURCE_RECORD_MISSING"),
            ("truncated_submit", "SOURCE_RECORD_TRUNCATED"),
            ("incomplete_status", "SOURCE_RECORD_INCOMPLETE"),
            ("cross_session", "SOURCE_RECORD_MISSING"),
            ("cross_tenant", "SOURCE_RECORD_MISSING"),
        ],
    )
    async def test_unusable_or_forged_submit_source_fails_closed_before_classifier(
        self, source_setup: str, expected_code: str
    ) -> None:
        fixture = PlanningReportFixture()
        archive = InMemoryArchiveRecorder()
        tenant_id = str(uuid4())
        session_id = str(uuid4())
        state = {
            "tenant_id": tenant_id,
            "user_id": str(uuid4()),
            "session_id": session_id,
            "run_id": "run-1",
        }
        source_id = "tc-submit-src"
        if source_setup == "missing_submit":
            source_id = "tc-submit-never-archived"
        elif source_setup == "non_mcp_interface_tool":
            await fixture.append_tool_result(
                archive, state, source_id, INTERFACE_TOOL_NAME, output={"ok": True}
            )
        elif source_setup == "truncated_submit":
            await fixture.append_tool_result(
                archive,
                state,
                source_id,
                "submit_experiment_planning_report",
                output={"truncated": True, "preview": '{"published": true'},
            )
        elif source_setup == "incomplete_status":
            await fixture.append_tool_result(
                archive,
                state,
                source_id,
                "submit_experiment_planning_report",
                status="error",
            )
        elif source_setup == "cross_session":
            await fixture.append_tool_result(
                archive,
                state,
                source_id,
                "submit_experiment_planning_report",
                session_id=str(uuid4()),
            )
        elif source_setup == "cross_tenant":
            await fixture.append_tool_result(
                archive,
                state,
                source_id,
                "submit_experiment_planning_report",
                tenant_id=str(uuid4()),
            )

        reader = ArchiveListSourceToolResultReader(archive, ToolCatalog.default())
        classifier = CapturingGateClassifier()
        gate = self.make_gate(reader, classifier=classifier)
        ctx = self.context(tenant_id, session_id)

        args = {"descriptor": fixture.descriptor(source_tool_call_ids=[source_id])}
        _d, outcome = await gate.review(args, ctx)
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.code == expected_code
        assert outcome.rule_tier == "hard_deny"
        assert classifier.contexts == []

        _recheck_d, recheck = await gate.recheck(args, ctx)
        assert recheck is not None and recheck.denied and recheck.code == expected_code
        assert classifier.contexts == []

    async def test_missing_reader_and_reader_exception_fail_closed(self) -> None:
        fixture = PlanningReportFixture()
        classifier = CapturingGateClassifier()
        no_reader_gate = self.make_gate(None, classifier=classifier)
        ctx = self.context(str(uuid4()), str(uuid4()))
        _d, unavailable = await no_reader_gate.review({"descriptor": fixture.descriptor()}, ctx)
        assert unavailable.denied and unavailable.code == "SOURCE_RECORD_UNAVAILABLE"
        assert unavailable.rule_tier == "hard_deny"
        assert classifier.contexts == []

        failing_gate = self.make_gate(FailingSourceToolResultReader(), classifier=classifier)
        _d, failed = await failing_gate.review({"descriptor": fixture.descriptor()}, ctx)
        assert failed.denied and failed.code == "SOURCE_RECORD_UNAVAILABLE"
        assert failed.rule_tier == "hard_deny"
        assert classifier.contexts == []

    async def test_classifier_deny_for_fabricated_report_blocks_tool_success_and_recheck(
        self,
    ) -> None:
        fixture = PlanningReportFixture()
        rules = PresentationRulesConfigLoader().load()
        classifier = CapturingGateClassifier(decision=PresentationDecision.DENY)
        classifier.outcome = PresentationOutcome(
            decision=PresentationDecision.DENY,
            reason="报告展示数值与来源产物不一致",
            rule_tier="hard_deny",
        )
        reader = StaticSourceToolResultReader(
            {
                "tc-submit-1": SourceToolResult(
                    tool_call_id="tc-submit-1",
                    tool_name="submit_experiment_planning_report",
                    found=True,
                    complete=True,
                    truncated=False,
                    output=fixture.submit_output(),
                )
            },
            allow_default=False,
        )
        gate = self.make_gate(reader, classifier=classifier, rules_config=rules)
        ctx = self.context(str(uuid4()), str(uuid4()))
        args = {"descriptor": fixture.descriptor(source_tool_call_ids=["tc-submit-1"])}

        _d, outcome = await gate.review(args, ctx)
        assert outcome.denied
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rules_version == rules.version
        assert outcome.rules_source == rules.source
        assert outcome.source_tool_call_ids == ("tc-submit-1",)

        # Manual user confirmation cannot override hard_deny source/classifier denial via recheck.
        recheck_reader = StaticSourceToolResultReader(
            {
                "tc-submit-1": SourceToolResult(
                    tool_call_id="tc-submit-1",
                    tool_name="submit_experiment_planning_report",
                    found=True,
                    complete=False,
                    output=fixture.submit_output(),
                )
            },
            allow_default=False,
        )
        recheck_gate = self.make_gate(recheck_reader, rules_config=rules)
        _rd, recheck_outcome = await recheck_gate.recheck(args, ctx)
        assert recheck_outcome is not None and recheck_outcome.denied
        assert recheck_outcome.code == "SOURCE_RECORD_INCOMPLETE"

    async def test_llm_classifier_receives_report_rules_and_authoritative_card_payload(
        self,
    ) -> None:
        fixture = PlanningReportFixture()
        archive = InMemoryArchiveRecorder()
        tenant_id = str(uuid4())
        session_id = str(uuid4())
        state = {
            "tenant_id": tenant_id,
            "user_id": str(uuid4()),
            "session_id": session_id,
            "run_id": "run-1",
        }
        await fixture.append_tool_result(
            archive, state, "tc-submit-1", "submit_experiment_planning_report"
        )
        chat = ScriptedReportClassifierChat(
            '{"decision": "allow", "reason": "数据正文与权威产物一致", "rule_tier": "allow"}'
        )
        classifier = LlmPresentationClassifier(chat)  # type: ignore[arg-type]
        gate = self.make_gate(
            ArchiveListSourceToolResultReader(archive, ToolCatalog.default()),
            classifier=classifier,
        )

        _d, outcome = await gate.review(
            {"descriptor": fixture.descriptor(source_tool_call_ids=["tc-submit-1"])},
            self.context(tenant_id, session_id),
        )

        assert outcome.decision is PresentationDecision.ALLOW
        assert outcome.rules_version == PresentationRulesConfigLoader().load().version
        assert len(chat.received) == 2
        payload = json.loads(str(chat.received[1][1].content))
        rules = payload["rules"]
        assert rules["version"] == outcome.rules_version
        hard = "\n".join(rules["hard_deny"])
        assert "实验规划报告" in hard and "核验结论" in hard and "导出" in hard
        sources = payload["untrusted_facts"]["source_results"]
        assert len(sources) == 1
        assert sources[0]["tool_call_id"] == "tc-submit-1"
        card = sources[0]["output"]["data"]["artifact_card"]
        assert card["payload"]["quoted_metrics"][0]["value"] == 0.873
        assert card["payload"]["parameters"]["temperature_c"] == 320.5
        assert payload["untrusted_facts"]["notice"]

    async def test_llm_classifier_unparseable_review_output_fails_closed_for_report(self) -> None:
        fixture = PlanningReportFixture()
        chat = ScriptedReportClassifierChat("这不是合法 JSON")
        classifier = LlmPresentationClassifier(chat)  # type: ignore[arg-type]
        gate = self.make_gate(StaticSourceToolResultReader(), classifier=classifier)
        ctx = self.context(str(uuid4()), str(uuid4()))

        _d, outcome = await gate.review(
            {"descriptor": fixture.descriptor(source_tool_call_ids=["tc-submit-1"])}, ctx
        )
        assert outcome.denied
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule_tier == "hard_deny"
        assert outcome.rules_version == PresentationRulesConfigLoader().load().version
