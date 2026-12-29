from __future__ import annotations

from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.repository import ArchiveRecorder
from runtime.app.artifacts import ArtifactPublisher
from runtime.app.context import ContextBudget, ToolResultRetention
from runtime.app.declarations import McpDeclarationPublisher, SuggestionDecisionTool
from runtime.app.events import EventWriter
from runtime.app.execution.emitter import SessionEventEmitter
from runtime.app.execution.interface_review import InterfacePresentationReview
from runtime.app.execution.model_turn import AgentModelCall, PromptComposer
from runtime.app.execution.review import ReviewCoordinator, ReviewJournal
from runtime.app.execution.tool_calls import (
    OperationLedger,
    ToolCallJournal,
    ToolCallRunner,
    ToolCompletionReporter,
    ToolExecutionCoordinator,
    ToolMessageBuilder,
)
from runtime.app.operations import InMemoryOperationStore, OperationStore
from runtime.app.presentation import PresentationReviewer
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.ports import FormalSolveRecordSource, TeamTaskReviewSource
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry


class ExecutionStack:
    """Assembles the durable collaborators that surround one thin ReAct loop."""

    def __init__(
        self,
        *,
        llm: BaseChatModel,
        tools: dict[str, Any] | None,
        skills: SkillRegistry,
        catalog: ToolCatalog,
        policy: ReviewPolicy,
        events: EventWriter,
        operations: OperationStore | None,
        archive: ArchiveRecorder | None,
        declarations: Any | None,
        tool_timeout_seconds: float = 10.0,
        context_budget: ContextBudget | None = None,
        presentation: PresentationReviewer | None = None,
        interface_prompt: str = "",
        tool_result_retention: ToolResultRetention | None = None,
        formal_solve_source: FormalSolveRecordSource | None = None,
        team_task_source: TeamTaskReviewSource | None = None,
    ) -> None:
        skill_tools = SkillActivationCommands(skills)
        emitter = SessionEventEmitter(events)
        capture = ArchiveCapture(archive)
        publisher = McpDeclarationPublisher(events, capture, decisions=declarations)
        budget = context_budget or ContextBudget()
        prompts = PromptComposer(
            skills,
            catalog,
            skill_tools,
            budget.resolve_mcp_tool_names(catalog.mcp_tool_names()),
            interface_prompt,
        )
        registry = dict(tools or {})
        registry["memory_index_ignore"] = SuggestionDecisionTool(publisher)
        messages = ToolMessageBuilder(tool_result_retention or ToolResultRetention())
        journal = ToolCallJournal(capture, messages)
        ledger = OperationLedger(operations or InMemoryOperationStore())
        runner = ToolCallRunner(registry, ArtifactPublisher(), tool_timeout_seconds)
        reporter = ToolCompletionReporter(emitter, publisher)
        review_journal = ReviewJournal(capture, emitter)
        self.model_call = AgentModelCall(llm, prompts, capture)
        self.review = ReviewCoordinator(
            policy,
            catalog,
            skill_tools,
            review_journal,
            InterfacePresentationReview(presentation),
            formal_solve_source=formal_solve_source,
            team_task_source=team_task_source,
        )
        self.tools = ToolExecutionCoordinator(
            skill_tools, runner, journal, ledger, reporter, messages
        )
