from __future__ import annotations

from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.repository import ArchiveRecorder
from runtime.app.artifacts import ArtifactPublisher
from runtime.app.compaction.model import CompactionConfig
from runtime.app.compaction.overflow import ProviderOverflowPolicy
from runtime.app.compaction.ports import (
    ArchiveSequenceLookup,
    CanonicalContentReader,
    ProjectionAlgorithmRegistry,
)
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import (
    InMemoryProjectionRepository,
    ProjectionRepository,
    RecorderArchiveSequenceLookup,
    TrajectoryContentReader,
)
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.context import ContextBudget, ToolResultRetention
from runtime.app.context_assembly import PromptAssembler
from runtime.app.declarations import McpDeclarationPublisher, SuggestionDecisionTool
from runtime.app.events import EventWriter
from runtime.app.execution.emitter import SessionEventEmitter
from runtime.app.execution.interface_review import InterfacePresentationReview
from runtime.app.execution.model_turn import AgentModelCall
from runtime.app.execution.ports import OverflowDetector
from runtime.app.execution.review import ReviewCoordinator, ReviewJournal
from runtime.app.execution.tool_calls import (
    OperationLedger,
    ToolCallJournal,
    ToolCallRunner,
    ToolCompletionReporter,
    ToolExecutionCoordinator,
    ToolMessageBuilder,
)
from runtime.app.hotnote.repository import HotNoteReader
from runtime.app.operations import InMemoryOperationStore, OperationStore
from runtime.app.presentation import PresentationReviewer
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.ports import FormalSolveRecordSource, TeamTaskReviewSource
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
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
        compaction_config: CompactionConfig | None = None,
        projection_repository: ProjectionRepository | None = None,
        archive_sequence_lookup: ArchiveSequenceLookup | None = None,
        archive_content_reader: CanonicalContentReader | None = None,
        hot_note_reader: HotNoteReader | None = None,
        algorithm_registry: ProjectionAlgorithmRegistry | None = None,
        overflow_policy: OverflowDetector | None = None,
    ) -> None:
        skill_tools = SkillActivationCommands(skills)
        emitter = SessionEventEmitter(events)
        capture = ArchiveCapture(archive)
        publisher = McpDeclarationPublisher(events, capture, decisions=declarations)
        budget = (context_budget or ContextBudget()).resolve_mcp_tool_names(
            catalog.mcp_tool_names()
        )
        compactor = None
        if compaction_config is not None:
            compactor = ContextCompactor(
                config=compaction_config,
                repository=projection_repository or InMemoryProjectionRepository(),
                sequence_lookup=archive_sequence_lookup
                or RecorderArchiveSequenceLookup(archive),
                trajectory=capture,
                context_budget=budget,
                content_reader=archive_content_reader or TrajectoryContentReader(capture),
                algorithm_registry=algorithm_registry or AlgorithmRegistry.default(budget),
            )
        self.compactor = compactor
        self.context_assembly = PromptAssembler(
            catalog,
            skill_tools,
            AgentPromptBuilder(skills, interface_prompt),
            budget,
            capture,
            compaction=compactor,
            hot_note_reader=hot_note_reader,
        )
        registry = dict(tools or {})
        registry["memory_index_ignore"] = SuggestionDecisionTool(publisher)
        messages = ToolMessageBuilder(tool_result_retention or ToolResultRetention())
        journal = ToolCallJournal(capture, messages)
        ledger = OperationLedger(operations or InMemoryOperationStore())
        runner = ToolCallRunner(registry, ArtifactPublisher(), tool_timeout_seconds)
        reporter = ToolCompletionReporter(emitter, publisher)
        review_journal = ReviewJournal(capture, emitter)
        self.model_call = AgentModelCall(
            llm,
            self.context_assembly,
            capture,
            overflow_policy=overflow_policy or ProviderOverflowPolicy(),
        )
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
