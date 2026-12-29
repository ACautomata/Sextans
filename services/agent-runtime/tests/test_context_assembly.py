from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.collaboration import TeammateRunCoordinator
from runtime.app.context import ContextBudget
from runtime.app.context_assembly import PromptAssembler
from runtime.app.events import NullEventWriter
from runtime.app.execution.stack import ExecutionStack
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    RuntimeMessage,
    RuntimeRunRequest,
    TeammateBudget,
    TeammateRunRequest,
)


class PromptCaptureTurns:
    def __init__(self, turns: list[AIMessage]) -> None:
        self._turns = turns
        self.seen: list[list[dict[str, Any]]] = []

    def build(self, messages: list[Any], index: int, session_id: str) -> AIMessage:
        position = len(self.seen)
        self.seen.append([message.model_dump(mode="json") for message in messages])
        return self._turns[min(position, len(self._turns) - 1)]


class AssemblyCallRecorder:
    def __init__(self, delegate: Any) -> None:
        self._delegate = delegate
        self.calls: list[list[dict[str, Any]]] = []

    async def invoke(self, state: dict[str, Any], schemas: list[dict[str, Any]]):
        self.calls.append(list(schemas))
        return await self._delegate(state, schemas)


class TestPromptAssembler:
    async def test_assembles_system_history_and_archive_trim_decision_at_one_seam(self) -> None:
        archive = InMemoryArchiveRecorder()
        trajectory = ArchiveCapture(archive)
        context_budget = ContextBudget(max_tokens=3000, tool_output_max_chars=12000)
        assembler = PromptAssembler(
            ToolCatalog([]),
            SkillActivationCommands(SkillRegistry.default()),
            AgentPromptBuilder(SkillRegistry.default()),
            context_budget,
            trajectory,
        )
        state = {
            "session_id": str(uuid4()),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "request_id": "req-assembly-1",
            "run_id": "run-assembly-1",
            "messages": [
                HumanMessage(content="旧约束" * 1500, id="msg-old"),
                HumanMessage(content="最新问题", id="msg-new"),
            ],
        }
        schemas = assembler.schemas_for(state)

        assembly = await assembler.assemble(state, schemas)

        assert assembly.system_prompt.startswith("你是电池化工智能工作台")
        assert [message.id for message in assembly.messages] == ["msg-new"]
        assert assembly.dropped_messages >= 1
        assert assembly.prompt_trimmed is True
        assert len(assembly.trim.references) == 1
        assert len(assembly.trim.records) == 1
        detail = assembly.trim.records[0].to_payload()
        assert detail["message_id"] == "msg-old"
        assert detail["omitted"] is True
        assert detail["truncated"] is False
        trim_payload = assembly.trimmed_payload()
        assert trim_payload["omitted_record_ids"] == [
            str(ref) for ref in assembly.trim.references
        ]
        assert trim_payload["omitted_records"] == [detail]
        request_payload = assembly.request_payload(schemas)
        assert request_payload["prompt_trimmed"] is True
        assert request_payload["context_trim_record_ids"] == trim_payload["omitted_record_ids"]
        assert request_payload["tools"] == schemas
        assert request_payload["messages"] == [
            message.model_dump(mode="json") for message in assembly.input_messages
        ]
        assert assembly.input_messages[0].content == assembly.system_prompt
        records = await archive.list_records(UUID(state["session_id"]))
        archived_ids = {record.id for record in records}
        assert {UUID(oid) for oid in trim_payload["omitted_record_ids"]} <= archived_ids

    async def test_model_call_uses_one_shared_assembly_seam_every_turn(
        self, monkeypatch
    ) -> None:
        archive = InMemoryArchiveRecorder()
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog))
        turns = PromptCaptureTurns(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "search_compounds",
                            "args": {"query": "添加剂"},
                            "id": "call-assembly-1",
                        }
                    ],
                ),
                AIMessage(content="最终结论"),
            ]
        )
        model = ScriptedToolModel(turn_builder=turns.build)
        execution = ExecutionStack(
            llm=model,
            tools={"search_compounds": lambda args: {"ok": True, "result": "大" * 6000}},
            skills=skills,
            catalog=catalog,
            policy=policy,
            events=NullEventWriter(),
            operations=None,
            archive=archive,
            declarations=None,
            context_budget=ContextBudget(max_tokens=3000, tool_output_max_chars=1500),
        )
        recorder = AssemblyCallRecorder(execution.context_assembly.assemble)
        monkeypatch.setattr(execution.context_assembly, "assemble", recorder.invoke)
        graph = ReActGraph(
            model,
            checkpointer=InMemorySaver(),
            execution=execution,
            archive=archive,
        ).compile()
        orchestrator = RunOrchestrator(graph, NullEventWriter(), archive=archive)
        request = RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(),
                seq=1,
                content=[{"type": "text", "text": "查询添加剂：" + ("参数要求" * 1200)}],
            ),
            request_id="req-assembly-tool",
            run_id="run-assembly-tool",
            allowed_tools=["search_compounds"],
            active_skills=[],
        )
        await orchestrator.run(request, "run-assembly-tool")

        assert len(recorder.calls) == 2
        assert len(turns.seen) == 2
        records = await archive.list_records(request.session_id)
        requests = [record for record in records if record.kind == "model.request"]
        trims = [record for record in records if record.kind == "context.trimmed"]
        assert len(requests) == 2
        assert trims
        trim_by_seq = {record.sequence: record for record in trims}
        for index, req in enumerate(requests):
            assert req.payload["messages"] == turns.seen[index]
            assert [UUID(value) for value in req.payload["context_trim_record_ids"]] == list(
                req.references
            )
            if req.payload["prompt_trimmed"]:
                preceding = trim_by_seq.get(req.sequence - 1)
                assert preceding is not None
                assert preceding.references == req.references
                assert (
                    preceding.payload["omitted_record_ids"]
                    == req.payload["context_trim_record_ids"]
                )
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        assert len(snapshot.values["messages"]) == 4

    async def test_main_assistant_and_teammate_share_the_same_assembly_seam(
        self, monkeypatch
    ) -> None:
        archive = InMemoryArchiveRecorder()
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog))
        turns = PromptCaptureTurns(
            [
                AIMessage(content="主助手结论"),
                AIMessage(content="协作者第一轮结论"),
                AIMessage(content="协作者第二轮结论"),
            ]
        )
        model = ScriptedToolModel(turn_builder=turns.build)
        execution = ExecutionStack(
            llm=model,
            tools={},
            skills=skills,
            catalog=catalog,
            policy=policy,
            events=NullEventWriter(),
            operations=None,
            archive=archive,
            declarations=None,
            context_budget=ContextBudget(max_tokens=3000, tool_output_max_chars=1500),
        )
        recorder = AssemblyCallRecorder(execution.context_assembly.assemble)
        monkeypatch.setattr(execution.context_assembly, "assemble", recorder.invoke)
        graph = ReActGraph(
            model,
            checkpointer=InMemorySaver(),
            execution=execution,
            archive=archive,
        ).compile()
        orchestrator = RunOrchestrator(graph, NullEventWriter(), archive=archive)
        tenant_id = uuid4()
        user_id = uuid4()
        task_id = uuid4()
        teammate_id = uuid4()
        teammate_actor = f"teammate:{teammate_id}"

        await orchestrator.run(
            RuntimeRunRequest(
                session_id=task_id,
                tenant_id=tenant_id,
                user_id=user_id,
                session_kind="research_task",
                message=RuntimeMessage(
                    id=uuid4(), seq=1, content=[{"type": "text", "text": "主任务问题"}]
                ),
                request_id="req-main-shared",
                run_id="run-main-shared",
                allowed_tools=[],
                active_skills=[],
            ),
            "run-main-shared",
        )
        coordinator = TeammateRunCoordinator(orchestrator)
        for index, task_text in enumerate(("队友旧约束" * 1500, "队友新问题")):
            await coordinator.execute(
                TeammateRunRequest(
                    research_task_id=task_id,
                    teammate_id=teammate_id,
                    actor_id=teammate_actor,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    role="member",
                    name="调查员",
                    task=task_text,
                    team_task_id=uuid4(),
                    tools=[],
                    context_refs=[],
                    budget=TeammateBudget(max_tool_calls=2, timeout_seconds=30),
                    run_id=f"teammate-run-shared-{index}",
                    request_id=f"teammate-request-shared-{index}",
                )
            )

        assert len(recorder.calls) == 3
        assert len(turns.seen) == 3
        records = await archive.list_records(task_id)
        requests = [record for record in records if record.kind == "model.request"]
        assert len(requests) == 3
        for index, req in enumerate(requests):
            assert req.payload["messages"] == turns.seen[index]
        main_request = requests[0]
        assert main_request.actor.kind == "main_assistant"
        assert main_request.payload["prompt_trimmed"] is False
        assert main_request.payload["context_trim_record_ids"] == []
        assert main_request.references == ()

        teammate_requests = requests[1:]
        teammate_trims = [
            record
            for record in records
            if record.kind == "context.trimmed" and record.actor.kind == "teammate"
        ]
        assert teammate_trims
        assert all(record.actor.id == teammate_actor for record in teammate_trims)
        trim_by_seq = {record.sequence: record for record in teammate_trims}
        trimmed_teammate_request = next(
            record for record in teammate_requests if record.payload["prompt_trimmed"]
        )
        preceding = trim_by_seq.get(trimmed_teammate_request.sequence - 1)
        assert preceding is not None
        assert trimmed_teammate_request.references == preceding.references
        assert (
            trimmed_teammate_request.payload["context_trim_record_ids"]
            == preceding.payload["omitted_record_ids"]
        )
        assert [
            str(ref) for ref in trimmed_teammate_request.references
        ] == trimmed_teammate_request.payload["context_trim_record_ids"]

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": f"teammate:{teammate_id}"}}
        )
        assert len(snapshot.values["messages"]) == 4

    async def test_system_history_and_trim_stages_compose_in_order(self) -> None:
        archive = InMemoryArchiveRecorder()
        assembler = PromptAssembler(
            ToolCatalog([]),
            SkillActivationCommands(SkillRegistry.default()),
            AgentPromptBuilder(SkillRegistry.default()),
            ContextBudget(max_tokens=3000, tool_output_max_chars=12000),
            ArchiveCapture(archive),
        )
        state = {
            "session_id": str(uuid4()),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "request_id": "req-assembly-compose",
            "run_id": "run-assembly-compose",
            "messages": [
                HumanMessage(content="初始约束：" + ("约束" * 2500), id="compose-old"),
                HumanMessage(content="当前约束", id="compose-new"),
            ],
        }
        schemas = assembler.schemas_for(state)

        system_prompt = assembler.system_block(state)
        window = assembler.history_view(state, system_prompt, schemas)
        trim = await assembler.trim_decision(state, window)
        combined = await assembler.assemble(state, schemas)

        assert window.system_prompt == combined.system_prompt
        assert window.messages == combined.messages
        assert window.dropped_messages == combined.dropped_messages
        assert trim.references == combined.trim.references
        assert [record.to_payload() for record in trim.records] == [
            record.to_payload() for record in combined.trim.records
        ]
