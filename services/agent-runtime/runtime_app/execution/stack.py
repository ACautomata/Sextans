from __future__ import annotations

from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from runtime_app.archive.capture import ArchiveCapture
from runtime_app.archive.repository import ArchiveRecorder
from runtime_app.artifacts import ArtifactPublisher
from runtime_app.context import ContextBudget
from runtime_app.declarations import McpDeclarationPublisher, SuggestionDecisionTool
from runtime_app.events import EventWriter
from runtime_app.execution.emitter import SessionEventEmitter
from runtime_app.execution.model_turn import AgentModelCall, PromptComposer
from runtime_app.execution.review import ReviewCoordinator, ReviewJournal
from runtime_app.execution.tool_calls import (
    OperationLedger,
    ToolCallJournal,
    ToolCallRunner,
    ToolCompletionReporter,
    ToolExecutionCoordinator,
    ToolMessageBuilder,
)
from runtime_app.operations import InMemoryOperationStore, OperationStore
from runtime_app.review.policy import ReviewPolicy
from runtime_app.skills.activation import SkillActivationTools
from runtime_app.skills.catalog import ToolCatalog
from runtime_app.skills.registry import SkillRegistry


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
    ) -> None:
        skill_tools = SkillActivationTools(skills)
        emitter = SessionEventEmitter(events)
        capture = ArchiveCapture(archive)
        publisher = McpDeclarationPublisher(events, capture, decisions=declarations)
        prompts = PromptComposer(
            skills,
            catalog,
            skill_tools,
            context_budget or ContextBudget(),
        )
        registry = dict(tools or {})
        registry["memory_index_ignore"] = SuggestionDecisionTool(publisher)
        messages = ToolMessageBuilder(prompts)
        journal = ToolCallJournal(capture, messages)
        ledger = OperationLedger(operations or InMemoryOperationStore())
        runner = ToolCallRunner(registry, ArtifactPublisher(), tool_timeout_seconds)
        reporter = ToolCompletionReporter(emitter, publisher)
        review_journal = ReviewJournal(capture, emitter)
        self.model_call = AgentModelCall(llm, prompts, capture)
        self.review = ReviewCoordinator(policy, catalog, skill_tools, review_journal)
        self.tools = ToolExecutionCoordinator(
            skill_tools, runner, journal, ledger, reporter, messages
        )
