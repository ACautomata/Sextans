from __future__ import annotations

from typing import Annotated, Any, TypedDict

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AnyMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt

from runtime.app.compaction.model import CompactionConfig
from runtime.app.compaction.ports import (
    ArchiveSequenceLookup,
    CanonicalContentReader,
)
from runtime.app.compaction.repository import ProjectionRepository
from runtime.app.context import ContextBudget, ToolResultRetention
from runtime.app.events import EventWriter, NullEventWriter
from runtime.app.execution.stack import ExecutionStack
from runtime.app.hotnote.repository import HotNoteReader
from runtime.app.operations import OperationStore
from runtime.app.presentation import PresentationReviewer
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.ports import FormalSolveRecordSource, TeamTaskReviewSource
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry


class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    goal: dict[str, Any] | None
    session_id: str
    stage: str | None
    session_kind: str
    tenant_id: str
    user_id: str
    available_skills: list[str]
    active_skills: list[str]
    artifacts: list[str]
    review_mode: str
    pending_review: dict[str, Any] | None
    pending_gate: dict[str, Any] | None
    tool_call_times: list[str]
    request_id: str
    run_id: str
    role: str
    handoff_context: dict[str, Any] | None
    handoff_init_status: str | None
    pending_waits: list[dict[str, Any]]
    presentation_turn_aborted: bool
    actor_kind: str
    actor_id: str
    allowed_tools: list[str] | None
    context_refs: list[str]
    max_tool_calls: int
    available_tools: list[str] | None
    team_task_id: str | None
    work_id: str
    delivered_input_ids: list[str]
    execution_id: str | None


class ReActGraph:
    """Thin ReAct loop: agent -> auto_review -> (human_gate) -> tools -> agent, or END.

    Unified research tasks and their teammates share this graph and differ only by
    configuration; legacy stage sessions use the same graph for historical read-only
    compatibility. Model capture, review, archiving, operations and declarations are
    delegated to the injected ExecutionStack rather than performed by the loop.
    """

    def __init__(
        self,
        llm: BaseChatModel,
        tools: dict[str, Any] | None = None,
        checkpointer: Any = None,
        *,
        policy: ReviewPolicy | None = None,
        skills: SkillRegistry | None = None,
        catalog: ToolCatalog | None = None,
        events: EventWriter | None = None,
        tool_timeout_seconds: float = 10.0,
        context_budget: ContextBudget | None = None,
        tool_result_retention: ToolResultRetention | None = None,
        operations: OperationStore | None = None,
        archive: Any | None = None,
        declarations: Any | None = None,
        execution: ExecutionStack | None = None,
        presentation: PresentationReviewer | None = None,
        interface_prompt: str = "",
        formal_solve_source: FormalSolveRecordSource | None = None,
        team_task_source: TeamTaskReviewSource | None = None,
        compaction_config: CompactionConfig | None = None,
        projection_repository: ProjectionRepository | None = None,
        archive_sequence_lookup: ArchiveSequenceLookup | None = None,
        archive_content_reader: CanonicalContentReader | None = None,
        hot_note_reader: HotNoteReader | None = None,
    ) -> None:
        self._checkpointer = checkpointer
        if execution is None:
            resolved_skills = skills or SkillRegistry.default()
            resolved_catalog = catalog or ToolCatalog.default()
            resolved_policy = policy or ReviewPolicy(
                DeterministicReviewRules.default(resolved_skills, resolved_catalog)
            )
            execution = ExecutionStack(
                llm=llm,
                tools=tools,
                skills=resolved_skills,
                catalog=resolved_catalog,
                policy=resolved_policy,
                events=events or NullEventWriter(),
                operations=operations,
                archive=archive,
                declarations=declarations,
                tool_timeout_seconds=tool_timeout_seconds,
                context_budget=context_budget,
                presentation=presentation,
                interface_prompt=interface_prompt,
                tool_result_retention=tool_result_retention,
                formal_solve_source=formal_solve_source,
                team_task_source=team_task_source,
                compaction_config=compaction_config,
                projection_repository=projection_repository,
                archive_sequence_lookup=archive_sequence_lookup,
                archive_content_reader=archive_content_reader,
                hot_note_reader=hot_note_reader,
            )
        self._execution = execution

    async def _agent_node(self, state: AgentState) -> dict[str, Any]:
        return await self._execution.model_call.execute(state)

    async def _auto_review_node(self, state: AgentState) -> dict[str, Any]:
        return await self._execution.review.auto_review(state)

    async def _human_gate_node(self, state: AgentState) -> dict[str, Any]:
        gate = state["pending_gate"] or {}
        response = interrupt(
            {"interrupt_id": gate.get("interrupt_id"), "reviews": gate.get("reviews", [])}
        )
        return await self._execution.review.resolve_gate(state, response)

    async def _tools_node(self, state: AgentState) -> dict[str, Any]:
        return await self._execution.tools.execute(state)

    @staticmethod
    def _route_after_tools(state: AgentState) -> str:
        if state.get("pending_waits") or state.get("presentation_turn_aborted"):
            return END
        return "agent"

    @staticmethod
    def _route_after_agent(state: AgentState) -> str:
        last = state["messages"][-1]
        return "auto_review" if getattr(last, "tool_calls", None) else END

    @staticmethod
    def _route_after_review(state: AgentState) -> str:
        return "human_gate" if state.get("pending_gate") else "tools"

    @staticmethod
    def _route_after_gate(state: AgentState) -> str:
        return "tools"

    def compile(self):
        graph = StateGraph(AgentState)
        graph.add_node("agent", self._agent_node)
        graph.add_node("auto_review", self._auto_review_node)
        graph.add_node("human_gate", self._human_gate_node)
        graph.add_node("tools", self._tools_node)
        graph.add_edge(START, "agent")
        graph.add_conditional_edges(
            "agent", self._route_after_agent, {"auto_review": "auto_review", END: END}
        )
        graph.add_conditional_edges(
            "auto_review",
            self._route_after_review,
            {"human_gate": "human_gate", "tools": "tools"},
        )
        graph.add_conditional_edges("human_gate", self._route_after_gate, {"tools": "tools"})
        graph.add_conditional_edges("tools", self._route_after_tools, {"agent": "agent", END: END})
        return graph.compile(checkpointer=self._checkpointer)
