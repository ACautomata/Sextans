from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

from domain_validation_support import DomainValidationTestReport
from langchain_core.messages import AIMessage, SystemMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.artifacts import ArtifactPublisher
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedChatModel, ScriptedToolModel
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import RuntimeMessage, RuntimeRunRequest, SSEEventType


class RankInvoker:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    async def invoke(self, args: dict[str, Any], context) -> dict[str, Any]:
        return self._payload


class ValidateInvoker:
    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self._calls = calls

    async def invoke(self, args: dict[str, Any], context) -> dict[str, Any]:
        self._calls.append(args)
        return {"ok": True, "validated": True}


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class TestSkillArtifactGraph:
    def make_request(self, active_skills: list[str] | None = None) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "切换能力并筛选候选分子"}]
            ),
            request_id="req-42",
            active_skills=active_skills
            if active_skills is not None
            else ["molecule_screening", "literature_search"],
        )

    def tool_call(self, name: str, args: dict[str, Any], call_id: str) -> AIMessage:
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])

    async def test_graph_activates_and_deactivates_skills_and_emits_events(self) -> None:
        model = ScriptedToolModel(
            turns=[
                self.tool_call("activate_skill", {"skill_id": "formulation_screening"}, "call-1"),
                self.tool_call("deactivate_skill", {"skill_id": "literature_search"}, "call-2"),
                AIMessage(content="已切换能力"),
            ]
        )
        writer = FakeEventWriter()
        graph = ReActGraph(
            model,
            tools={},
            checkpointer=InMemorySaver(),
            skills=SkillRegistry.default(),
            catalog=ToolCatalog.default(),
            events=writer,
        ).compile()
        request = self.make_request()

        await RunOrchestrator(graph, writer).run(request, "run-1")

        activated = [e for e in writer.events if e[1] == SSEEventType.SKILL_ACTIVATED]
        deactivated = [e for e in writer.events if e[1] == SSEEventType.SKILL_DEACTIVATED]
        assert len(activated) == 1
        assert activated[0][2]["skill_id"] == "formulation_screening"
        assert activated[0][2]["name"] == "配方筛查"
        assert activated[0][2]["action"] == "activated"
        assert activated[0][2]["active_skills"] == [
            "molecule_screening",
            "literature_search",
            "formulation_screening",
        ]
        assert activated[0][2]["tenant_id"] == str(request.tenant_id)
        assert len(deactivated) == 1
        assert deactivated[0][2]["skill_id"] == "literature_search"
        assert deactivated[0][2]["name"] == "文献检索"
        assert deactivated[0][2]["action"] == "deactivated"
        assert deactivated[0][2]["active_skills"] == ["molecule_screening", "formulation_screening"]

        # Built-in capability tools are not MCP calls, so they are not reviewed.
        assert not [e for e in writer.events if e[1] == SSEEventType.REVIEW_DECIDED]
        assert not [e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_STARTED]

        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        assert snapshot.values["active_skills"] == ["molecule_screening", "formulation_screening"]
        messages = snapshot.values["messages"]
        assert [m.type for m in messages] == ["human", "ai", "tool", "ai", "tool", "ai"]
        first_result = json.loads(messages[2].content)
        assert first_result["ok"] is True
        assert first_result["skill_id"] == "formulation_screening"
        assert "配方筛查" in first_result["message"]

    async def test_activating_unknown_skill_returns_error_envelope_without_changing_state(
        self,
    ) -> None:
        model = ScriptedToolModel(
            turns=[
                self.tool_call("activate_skill", {"skill_id": "no_such_skill"}, "call-1"),
                AIMessage(content="未找到该能力"),
            ]
        )
        writer = FakeEventWriter()
        graph = ReActGraph(
            model,
            tools={},
            checkpointer=InMemorySaver(),
            skills=SkillRegistry.default(),
            catalog=ToolCatalog.default(),
            events=writer,
        ).compile()
        request = self.make_request(["molecule_screening"])

        await RunOrchestrator(graph, writer).run(request, "run-2")

        assert not [e for e in writer.events if e[1] == SSEEventType.SKILL_ACTIVATED]
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        assert snapshot.values["active_skills"] == ["molecule_screening"]
        result = json.loads(snapshot.values["messages"][2].content)
        assert result["ok"] is False
        assert result["error"]["code"] == "INVALID_INPUT"
        assert result["error"]["retryable"] is False

    async def test_graph_publishes_artifact_card_and_emits_artifact_created_event(self) -> None:
        card = {
            "schema_version": "1",
            "artifact_type": "molecule_candidates",
            "title": "候选分子（2 个）",
            "summary": "已按 2 个候选分子排序，前列：M-002、M-001",
            "payload": {
                "candidates": [
                    {
                        "molecule_id": "M-002",
                        "name": "碳酸乙烯酯",
                        "rank": 1,
                        "rationale": "HOMO 能级 -7.1",
                    },
                    {
                        "molecule_id": "M-001",
                        "name": "1,3-丙烷磺酸内酯",
                        "rank": 2,
                        "rationale": "HOMO 能级 -6.8",
                    },
                ],
                "criteria": {"weights": {"homo_ev": -1.0}, "ranges": {}, "top_k": 10},
            },
            "refs": [],
        }

        card = DomainValidationTestReport.bind(
            card, "0190f000-0000-7000-8000-0000000000d1", "molecule_candidates"
        )
        payload = {
            "ok": True,
            "schema_version": "1",
            "ranked": [{"rank": 1, "molecule_id": "M-002"}],
            "excluded": [],
            "criteria": {"weights": {"homo_ev": -1.0}, "ranges": {}, "top_k": 10},
            "artifact_card": card,
            "summary": "已按 2 个候选分子排序",
        }

        model = ScriptedToolModel(
            turns=[
                self.tool_call(
                    "rank_candidates",
                    {
                        "candidates": [{"molecule_id": "M-001"}],
                        "criteria": {"weights": {"homo_ev": -1.0}},
                    },
                    "call-rank",
                ),
                AIMessage(content="已整理候选分子产物"),
            ]
        )
        writer = FakeEventWriter()
        graph = ReActGraph(
            model,
            tools={"rank_candidates": RankInvoker(payload)},
            checkpointer=InMemorySaver(),
            skills=SkillRegistry.default(),
            catalog=ToolCatalog.default(),
            events=writer,
        ).compile()
        request = self.make_request(["molecule_screening"])

        await RunOrchestrator(graph, writer).run(request, "run-3")

        created = [e for e in writer.events if e[1] == SSEEventType.ARTIFACT_CREATED]
        assert len(created) == 1
        data = created[0][2]
        assert data["artifact_type"] == "molecule_candidates"
        assert data["title"] == "候选分子（2 个）"
        assert data["tenant_id"] == str(request.tenant_id)
        assert data["tool_call_id"] == "call-rank"
        artifact_id = data["artifact_id"]
        assert artifact_id
        assert data["refs"] == []
        assert data["payload"]["candidates"][0]["molecule_id"] == "M-002"
        assert data["schema_version"] == "1"

        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        assert snapshot.values["artifacts"] == [artifact_id]
        tool_message = snapshot.values["messages"][2]
        tool_payload = json.loads(tool_message.content)
        assert tool_payload["artifact_card"]["refs"] == []
        assert tool_payload["artifact_card"]["artifact_id"] == artifact_id

        types = [e[1] for e in writer.events]
        assert types.index(SSEEventType.TOOL_CALL_COMPLETED) < types.index(
            SSEEventType.ARTIFACT_CREATED
        )

    async def test_activated_skills_persist_across_followup_messages(self) -> None:
        calls: list[dict[str, Any]] = []

        args = {"components": [{"name": "碳酸乙烯酯"}]}
        model = ScriptedToolModel(
            turns=[
                self.tool_call("activate_skill", {"skill_id": "formulation_rules"}, "call-1"),
                self.tool_call("deactivate_skill", {"skill_id": "literature_search"}, "call-2"),
                AIMessage(content="已启用配方规则校验并停用文献检索"),
                self.tool_call("validate_formulation", args, "call-3"),
                AIMessage(content="第二轮校验完成"),
            ]
        )
        writer = FakeEventWriter()
        graph = ReActGraph(
            model,
            tools={"validate_formulation": ValidateInvoker(calls)},
            checkpointer=InMemorySaver(),
            skills=SkillRegistry.default(),
            catalog=ToolCatalog.default(),
            events=writer,
        ).compile()
        orchestrator = RunOrchestrator(graph, writer)
        request = self.make_request(["molecule_screening", "literature_search"])

        await orchestrator.run(request, "run-1")
        followup = request.model_copy(
            update={
                "message": RuntimeMessage(
                    id=uuid4(), seq=2, content=[{"type": "text", "text": "继续校验配方"}]
                ),
                "request_id": "req-followup",
                "active_skills": [],
            }
        )
        await orchestrator.run(followup, "run-2")

        assert calls == [args]
        reviews = [
            data for _sid, kind, data in writer.events if kind == SSEEventType.REVIEW_DECIDED
        ]
        assert [review["decision"] for review in reviews] == ["allow"]
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        assert snapshot.values["active_skills"] == [
            "molecule_screening",
            "formulation_rules",
        ]

    async def test_deactivating_all_skills_persists_empty_selection(self) -> None:
        model = ScriptedToolModel(
            turns=[
                self.tool_call("deactivate_skill", {"skill_id": "molecule_screening"}, "call-1"),
                self.tool_call("deactivate_skill", {"skill_id": "literature_search"}, "call-2"),
                AIMessage(content="已停用全部能力"),
                AIMessage(content="第二轮回复"),
            ]
        )
        graph = ReActGraph(
            model,
            tools={},
            checkpointer=InMemorySaver(),
            skills=SkillRegistry.default(),
            catalog=ToolCatalog.default(),
            events=FakeEventWriter(),
        ).compile()
        orchestrator = RunOrchestrator(graph, FakeEventWriter())
        request = self.make_request([])

        await orchestrator.run(request, "run-1")
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        assert snapshot.values["active_skills"] == []

        followup = request.model_copy(
            update={
                "message": RuntimeMessage(
                    id=uuid4(), seq=2, content=[{"type": "text", "text": "继续"}]
                ),
                "request_id": "req-followup",
            }
        )
        await orchestrator.run(followup, "run-2")

        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        assert snapshot.values["active_skills"] == []

    async def test_agent_prompt_discloses_available_skills_and_active_instructions(self) -> None:
        captured: list[list[Any]] = []

        def responder(messages):
            captured.append(list(messages))
            return "收到"

        graph = ReActGraph(
            ScriptedChatModel(responder=responder, delay_seconds=0),
            tools={},
            checkpointer=InMemorySaver(),
            skills=SkillRegistry.default(),
            catalog=ToolCatalog.default(),
        ).compile()
        request = self.make_request(["molecule_screening"])

        await RunOrchestrator(graph, FakeEventWriter()).run(request, "run-4")

        assert captured
        system_messages = [m for m in captured[0] if isinstance(m, SystemMessage)]
        assert len(system_messages) == 1
        prompt = str(system_messages[0].content)
        assert "分子筛查" in prompt
        assert "工作方法" in prompt
        assert "配方筛查" in prompt
        assert "规则校验结果必须来自配方规则库" not in prompt
        assert "activate_skill" in prompt
        assert "deactivate_skill" in prompt

    def test_exploratory_failure_keeps_original_report_as_unconfirmable_record(self) -> None:

        report = {
            "validation_id": "0190f000-0000-7000-8000-0000000000e1",
            "domain": "formulation_candidates",
            "status": "failed",
            "passed": False,
            "scope": {"domain": "配方", "covered": ["ratio.sum"], "limitations": ["仅当前规则"]},
            "input": {"components": [{"name": "禁用组分", "ratio": 1.0}]},
            "input_hash": "sha256:" + "a" * 64,
            "rule_set_version": "rules-v1",
            "implementation_version": "impl-v1",
            "violations": [
                {
                    "code": "hard_constraint_failed",
                    "kind": "violation",
                    "message": "禁用组分",
                    "input_ref": "components[0]",
                    "details": {},
                }
            ],
        }
        card = {
            "artifact_type": "formulation_candidates",
            "title": "探索记录：未通过",
            "summary": "仅供修正，不是已核验候选",
            "payload": report["input"],
            "refs": ["evidence-1"],
            "artifact_id": None,
            "validation": report,
            "validation_state": "failed",
        }
        published = ArtifactPublisher().publish(
            {"ok": True, "validation": report, "artifact_card": card},
            tenant_id="tenant-1",
            tool_call_id="call-failed",
        )
        assert published.event is not None
        assert published.event.validation_state == "failed"
        assert published.event.artifact_id == published.payload["artifact_card"]["artifact_id"]
        assert published.event.payload == report["input"]
        assert published.event.refs == ["evidence-1"]
        assert published.payload["validation"] == report
