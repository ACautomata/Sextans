from __future__ import annotations

from typing import Any
from uuid import uuid4

from domain_validation_support import DomainValidationTestReport
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field, PrivateAttr
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    InterruptAction,
    InterruptResponse,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEventType,
)
from testsupport.skill_artifact_fixtures import FakeEventWriter, tool_calls


class PromptRecordingModel(BaseChatModel):
    """Scripted tool model that records the system prompt of every streamed turn."""

    prompts: list[str] = Field(default_factory=list)
    _delegate: ScriptedToolModel = PrivateAttr()

    def __init__(self) -> None:
        super().__init__()
        self._delegate = ScriptedToolModel(turns=[AIMessage(content="等待用户选择活动")])

    @property
    def _llm_type(self) -> str:
        return "prompt-recording-scripted-tool-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._delegate._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        self.prompts.append(str(messages[0].content))
        async for chunk in self._delegate._astream(
            messages, stop=stop, run_manager=run_manager, **kwargs
        ):
            yield chunk


class RevisingTool:
    def __init__(self, evidence_id: str) -> None:
        self._evidence_id = evidence_id
        self.supersedes = None
        self.artifact_id = None

    async def invoke(self, args: dict[str, Any], context) -> dict[str, Any]:
        revision = 2 if self.supersedes is not None else 1
        card = {
            "artifact_type": "formulation_candidates",
            "title": "配方修订",
            "summary": f"版本 {revision}",
            "payload": {"candidates": [{"formula_id": f"F{revision}"}]},
            "refs": [self._evidence_id],
            "supersedes_artifact_id": self.supersedes,
            "revision": revision,
        }
        card = DomainValidationTestReport.bind(
            card, self.artifact_id or uuid4(), "formulation_candidates"
        )
        self.artifact_id = card["artifact_id"]
        return {"ok": True, "artifact_card": card}


class RecordingTool:
    def __init__(self, name: str, calls: list[str]) -> None:
        self._name = name
        self._calls = calls

    async def invoke(self, args: dict[str, Any], context) -> dict[str, Any]:
        self._calls.append(self._name)
        return {"ok": True, "tool": self._name, "result": args}


class TestResearchTaskRuntime:
    def request(
        self, seq: int = 1, text: str = "先校验配方，再查分子并写实验材料"
    ) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            session_kind="research_task",
            message=RuntimeMessage(id=uuid4(), seq=seq, content=[{"type": "text", "text": text}]),
            request_id=f"req-{seq}",
            active_skills=[
                "formulation_rules",
                "molecule_screening",
                "material_writing",
                "literature_search",
            ],
        )

    async def test_research_task_composes_activities_in_any_order_and_revises_same_thread(
        self,
    ) -> None:
        calls: list[str] = []
        writer = FakeEventWriter()
        model = ScriptedToolModel(
            turns=[
                tool_calls.create("validate_formulation", {"components": [{"name": "EC"}]}, "f1"),
                tool_calls.create("search_compounds", {"query": "低阻抗添加剂"}, "m1"),
                tool_calls.create(
                    "render_experiment_plan", {"template_id": "electrolyte", "params": {}}, "t1"
                ),
                AIMessage(content="已完成初版方案"),
                tool_calls.create("validate_formulation", {"components": [{"name": "FEC"}]}, "f2"),
                AIMessage(content="已按新增约束修订方案"),
            ]
        )
        graph = ReActGraph(
            model,
            tools={
                name: RecordingTool(name, calls)
                for name in ("validate_formulation", "search_compounds", "render_experiment_plan")
            },
            checkpointer=InMemorySaver(),
            skills=SkillRegistry.default(),
            catalog=ToolCatalog.default(),
            events=writer,
        ).compile()
        first = self.request()
        await RunOrchestrator(graph, writer).run(first, "run-1")
        followup = self.request(2, "增加闪点约束，修订之前的计划").model_copy(
            update={"session_id": first.session_id}
        )
        await RunOrchestrator(graph, writer).run(followup, "run-2")

        assert calls == [
            "validate_formulation",
            "search_compounds",
            "render_experiment_plan",
            "validate_formulation",
        ]
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(first.session_id)}})
        assert snapshot.values["session_kind"] == "research_task"
        assert "stage" not in snapshot.values
        assert "handoff_context" not in snapshot.values
        assert "handoff_init_status" not in snapshot.values
        assert [
            message.content for message in snapshot.values["messages"] if message.type == "human"
        ] == ["先校验配方，再查分子并写实验材料", "增加闪点约束，修订之前的计划"]
        completed = [event for event in writer.events if event[1] == SSEEventType.RUN_COMPLETED]
        assert len(completed) == 2

    async def test_research_task_prompt_has_no_current_stage_or_molecule_default(self) -> None:
        model = PromptRecordingModel()
        writer = FakeEventWriter()
        graph = ReActGraph(model, tools={}, checkpointer=InMemorySaver(), events=writer).compile()
        task_request = self.request().model_copy(update={"active_skills": []})
        await RunOrchestrator(graph, writer).run(task_request, "run-prompt")

        assert model.prompts
        assert "当前阶段" not in model.prompts[0]
        assert "当前历史阶段" not in model.prompts[0]
        assert "交接文档" not in model.prompts[0]
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(task_request.session_id)}}
        )
        assert snapshot.values["active_skills"] == []

    async def test_research_task_publishes_a_revision_with_provenance_on_the_same_thread(
        self,
    ) -> None:
        evidence_id = "0190f000-0000-7000-8000-0000000000bb"

        writer = FakeEventWriter()
        tool = RevisingTool(evidence_id)
        model = ScriptedToolModel(
            turns=[
                tool_calls.create(
                    "validate_and_publish_formulation",
                    {"components": [{"name": "EC"}]},
                    "original-1",
                ),
                AIMessage(content="已完成初版配方"),
                tool_calls.create(
                    "validate_and_publish_formulation",
                    {"components": [{"name": "FEC"}]},
                    "revise-1",
                ),
                AIMessage(content="已修订配方"),
            ]
        )
        graph = ReActGraph(
            model,
            tools={"validate_and_publish_formulation": tool},
            checkpointer=InMemorySaver(),
            skills=SkillRegistry.default(),
            catalog=ToolCatalog.default(),
            events=writer,
        ).compile()
        first = self.request().model_copy(update={"active_skills": ["formulation_rules"]})
        orchestrator = RunOrchestrator(graph, writer)
        await orchestrator.run(first, "run-original")
        interrupt = next(
            event[2] for event in writer.events if event[1] == SSEEventType.INTERRUPT_REQUESTED
        )
        await orchestrator.resume(
            RuntimeResumeRequest(
                session_id=first.session_id,
                tenant_id=first.tenant_id,
                user_id=first.user_id,
                interrupt_id=interrupt["interrupt_id"],
                idempotency_key="confirm-original",
                response=InterruptResponse(action=InterruptAction.CONFIRM),
                request_id="confirm-original",
            ),
            "run-original-confirmed",
        )
        original = [
            event[2] for event in writer.events if event[1] == SSEEventType.ARTIFACT_CREATED
        ][0]
        tool.supersedes = original["artifact_id"]
        followup = self.request(2, "增加闪点约束，修订配方").model_copy(
            update={"session_id": first.session_id, "active_skills": ["formulation_rules"]}
        )

        await orchestrator.run(followup, "run-revision")
        interrupt = next(
            event[2]
            for event in reversed(writer.events)
            if event[1] == SSEEventType.INTERRUPT_REQUESTED
        )
        await orchestrator.resume(
            RuntimeResumeRequest(
                session_id=followup.session_id,
                tenant_id=followup.tenant_id,
                user_id=followup.user_id,
                interrupt_id=interrupt["interrupt_id"],
                idempotency_key="confirm-revision",
                response=InterruptResponse(action=InterruptAction.CONFIRM),
                request_id="confirm-revision",
            ),
            "run-revision-confirmed",
        )

        created = [event[2] for event in writer.events if event[1] == SSEEventType.ARTIFACT_CREATED]
        assert len(created) == 2
        revised = created[1]
        assert revised["supersedes_artifact_id"] == original["artifact_id"]
        assert revised["refs"] == [evidence_id]
        assert revised["revision"] == 2
        assert original["revision"] == 1
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(first.session_id)}})
        assert snapshot.values["artifacts"] == [original["artifact_id"], revised["artifact_id"]]
