from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sextans.contracts.artifacts import (
    AMOUNT_MIN,
    CANDIDATE_RANK_MIN,
    DURATION_MIN_FLOOR,
    RATIO_MAX,
    RATIO_MIN,
    STEP_ORDER_MIN,
    TOP_K_MAX,
    TOP_K_MIN,
    ArtifactCard,
    ArtifactCreatedData,
    ArtifactPayloadError,
    ArtifactPayloadRules,
    ArtifactPayloadViolation,
    ArtifactType,
    ExperimentPlanningReportPayload,
    ObjectiveConstraint,
    PlanningSection,
    QuotedMetric,
    RunReference,
    SubmitExperimentPlanningReportOutput,
    ValidateExperimentPlanningReportOutput,
)
from sextans.contracts.collaboration import (
    CreateTeammateInput,
    CreateTeammateOutput,
    CreateTeamTaskInput,
    SendTeamMessageInput,
    TeamAdjustmentInput,
    TeamBoardView,
    TeammateBudget,
    TeammateCancelRequest,
    TeammateRunRequest,
    TeammateStatus,
    TeammateSuggestion,
    TeammateView,
    TeamMessageView,
    TeamTaskView,
    UpdateTeamTaskInput,
)
from sextans.contracts.compaction import ManualCompactRequest, ManualCompactResponse
from sextans.contracts.events import (
    ActorKind,
    EventActor,
    EventEnvelope,
    EventReceipt,
    OperationAcceptedData,
    OperationCompletedData,
    OperationCompletionRequest,
    OperationWaitingData,
    OperationWakeup,
)
from sextans.contracts.formulation import (
    FindSimilarFormulationsInput,
    FindSimilarFormulationsOutput,
    FormulationCandidateRecord,
    FormulationCandidatesPayload,
    FormulationComponentInput,
    FormulationSpecQuery,
    FormulationValidationReport,
    RuleSeverity,
    SimilarFormulationRecord,
    ValidateAndPublishFormulationOutput,
    ValidateFormulationInput,
    ValidateFormulationOutput,
    ValidationFinding,
)
from sextans.contracts.generative_ui import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_PROGRAM_DOWNGRADE_CHARS,
    INTERFACE_PROGRAM_MAX_CHARS,
    INTERFACE_SCHEMA_VERSION,
    INTERFACE_TOOL_NAME,
    GenerateInterfaceInput,
    GenerateInterfaceOutput,
    InterfaceDescriptor,
    InterfaceGeneratedData,
    InterfaceSurface,
    PresentationDecision,
    PresentationRecord,
)
from sextans.contracts.goals import GoalSnapshot
from sextans.contracts.handoff import (
    MAX_HANDOFF_DEPTH,
    STAGE_ORDER,
    FormulationComponent,
    FormulationMaterialPayload,
    FormulationSpec,
    HandoffCandidate,
    HandoffConfirmedEvent,
    HandoffDocument,
    HandoffDraft,
    HandoffDraftContextReport,
    HandoffDraftOutput,
    HandoffDraftRequest,
    HandoffPayloadValidator,
    HandoffStatus,
    MoleculeFormulationPayload,
    StageChain,
)
from sextans.contracts.knowledge import (
    CorpusRecord,
    CorpusVisibility,
    EvidenceCard,
    FetchPassageInput,
    FetchPassageOutput,
    KnowledgeFilters,
    ListCorporaOutput,
    PassageDetail,
    PassageLocator,
    SearchKnowledgeInput,
    SearchKnowledgeOutput,
    SourceType,
)
from sextans.contracts.mcp import (
    CompoundFilters,
    CompoundRecord,
    GetCompoundInput,
    GetCompoundOutput,
    ImportCompoundsInput,
    ImportCompoundsOutput,
    MCPError,
    MCPErrorCode,
    MCPErrorEnvelope,
    NumericRange,
    SearchCompoundsInput,
    SearchCompoundsOutput,
)
from sextans.contracts.memory import (
    ArchiveReadInput,
    ArchiveReadOutput,
    ArchiveRecordHit,
    ArchiveSearchInput,
    ArchiveSearchOutput,
    ArchiveSqlQueryInput,
    ArchiveSqlQueryOutput,
    ArchiveWindowInput,
    ArchiveWindowOutput,
    DeclarativeMemoryEvent,
    HotNoteContent,
    HotNoteHistoryInput,
    HotNoteHistoryOutput,
    HotNoteReadInput,
    HotNoteReadOutput,
    HotNoteRevision,
    HotNoteUpdateInput,
    HotNoteUpdateOutput,
    MemoryIndexCreateInput,
    MemoryIndexListOutput,
    MemoryIndexOutput,
    MemoryIndexQueryInput,
    MemoryIndexQueryOutput,
    MemoryIndexReference,
    MemoryIndexReviseInput,
    MemoryIndexRevision,
)
from sextans.contracts.properties import (
    SUPPORTED_PROPERTIES,
    ComputePropertiesInput,
    ComputePropertiesOutput,
    ConformerAtom,
    ConformerBond,
    ConformerError,
    ExcludedCandidate,
    MoleculeConformer,
    MoleculeProperties,
    PropertySource,
    RankCandidate,
    RankCandidatesInput,
    RankCandidatesOutput,
    RankCriteria,
    RankedCandidate,
)
from sextans.contracts.skills import SkillActivationData
from sextans.contracts.templates import (
    BillOfMaterialsItem,
    ExperimentPlanPayload,
    ExperimentPlanSection,
    ExperimentStep,
    ListTemplatesOutput,
    RenderExperimentPlanInput,
    RenderExperimentPlanOutput,
    TemplateParameter,
    TemplateSummary,
)
from sextans.contracts.tool_results import (
    DeclarativeToolEvent,
    DomainDeclarations,
    MemoryIndexSuggestion,
    ToolResultEnvelope,
    ValidationCompleted,
)
from sextans.contracts.validation import (
    ArtifactValidationState,
    ValidationIssue,
    ValidationReport,
    ValidationScope,
    ValidationStatus,
)
from sextans.contracts.version import SCHEMA_VERSION


class ErrorCode(StrEnum):
    INVALID_INPUT = "INVALID_INPUT"
    NOT_FOUND = "NOT_FOUND"
    DATA_MISSING = "DATA_MISSING"
    TIMEOUT = "TIMEOUT"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    RATE_LIMITED = "RATE_LIMITED"
    ACCOUNT_LOCKED = "ACCOUNT_LOCKED"
    RUNTIME_CAPACITY_EXCEEDED = "RUNTIME_CAPACITY_EXCEEDED"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    FORBIDDEN = "FORBIDDEN"
    CONFLICT = "CONFLICT"
    INTERNAL = "INTERNAL"


class SSEEventType(StrEnum):
    MESSAGE_DELTA = "message.delta"
    MESSAGE_COMPLETED = "message.completed"
    TOOL_CALL_STARTED = "tool_call.started"
    TOOL_CALL_COMPLETED = "tool_call.completed"
    REVIEW_DECIDED = "review.decided"
    ARTIFACT_CREATED = "artifact.created"
    SKILL_ACTIVATED = "skill.activated"
    SKILL_DEACTIVATED = "skill.deactivated"
    INTERRUPT_REQUESTED = "interrupt.requested"
    INTERRUPT_RESOLVED = "interrupt.resolved"
    SESSION_STATUS = "session.status"
    ERROR = "error"
    RUN_COMPLETED = "run.completed"
    MEMORY_HOT_NOTE_UPDATED = "memory.hot_note.updated"
    MEMORY_INDEX_CREATED = "memory.index.created"
    MEMORY_INDEX_REVISED = "memory.index.revised"
    MEMORY_INDEX_SUGGESTED = "memory.index.suggested"
    MEMORY_INDEX_DECIDED = "memory.index.decided"
    MCP_DECLARATION = "mcp.declaration"
    OPERATION_STARTED = "operation.started"
    OPERATION_WAITING = "operation.waiting"
    OPERATION_COMPLETED = "operation.completed"
    GOAL_CHANGED = "goal.changed"
    TEAM_BOARD_UPDATED = "team.board.updated"
    INTERFACE_GENERATED = "interface.generated"


class ReviewDecision(StrEnum):
    ALLOW = "allow"
    ESCALATE = "escalate"
    DENY = "deny"


class ReviewMode(StrEnum):
    AUTO = "auto"
    MANUAL = "manual"


class InterruptAction(StrEnum):
    CONFIRM = "confirm"
    EDIT = "edit"
    REJECT = "reject"


class ToolCallStatus(StrEnum):
    PENDING = "pending"
    SUCCESS = "success"
    ERROR = "error"
    TIMEOUT = "timeout"


class RunState(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    INTERRUPTED = "interrupted"
    WAITING = "waiting"
    INITIALIZING_FAILED = "initializing_failed"
    ARCHIVE_FAILED = "archive_failed"


class MessageStatus(StrEnum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class RunStatus(StrEnum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    ERROR = "error"
    WAITING = "waiting"


class ContentBlock(BaseModel):
    type: Literal["text"] = "text"
    text: str


class SSEEvent(BaseModel):
    schema_version: str = SCHEMA_VERSION
    id: str
    type: SSEEventType
    session_id: str
    data: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class RuntimeMessage(BaseModel):
    id: UUID
    seq: int
    content: list[ContentBlock]


class RuntimeRunRequest(BaseModel):
    goal: GoalSnapshot | None = None
    session_id: UUID
    tenant_id: UUID
    user_id: UUID
    stage: Literal["molecule", "formulation", "material"] | None = None
    session_kind: Literal["research_task", "legacy_stage"] = "legacy_stage"
    message: RuntimeMessage | None = None
    preceding_messages: list[RuntimeMessage] = Field(default_factory=list)
    wakeups: list[OperationWakeup] = Field(default_factory=list)
    resume: RuntimeResumeRequest | None = None
    request_id: str
    review_mode: ReviewMode = ReviewMode.AUTO
    active_skills: list[str] = Field(default_factory=list)
    role: str | None = None
    run_id: str | None = None
    execution_id: str | None = None
    actor_kind: Literal["main_assistant", "teammate"] = "main_assistant"
    actor_id: str = "main"
    allowed_tools: list[str] | None = None
    context_refs: list[str] = Field(default_factory=list)
    max_tool_calls: int = 30
    team_task_id: UUID | None = None


class InterruptResponse(BaseModel):
    action: InterruptAction
    args: dict[str, Any] | None = None
    edits: dict[str, dict[str, Any]] | None = None

    def fingerprint(self) -> str:
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


class ResumeConfirmationData(BaseModel):
    confirmation_id: UUID
    confirmation_version: int
    resolved_version: int
    decided_by: UUID
    original_run_id: str
    tool_call_ids: list[str]


class RuntimeResumeRequest(BaseModel):
    session_id: UUID
    tenant_id: UUID
    user_id: UUID
    interrupt_id: str
    idempotency_key: str
    response: InterruptResponse
    request_id: str
    run_id: str | None = None
    execution_id: str | None = None
    actor_kind: Literal["main_assistant", "teammate"] = "main_assistant"
    actor_id: str = "main"
    confirmation: ResumeConfirmationData | None = None


class RunAccepted(BaseModel):
    run_id: str


class RuntimeCancelRequest(BaseModel):
    session_id: UUID
    tenant_id: UUID
    user_id: UUID
    run_id: str | None = None
    request_id: str


class RunCancelled(BaseModel):
    cancelled: bool
    run_id: str | None = None


class ReviewDecisionData(BaseModel):
    tenant_id: str
    tool_call_id: str
    tool_name: str
    mcp_server: str
    input: dict[str, Any] = Field(default_factory=dict)
    decision: ReviewDecision
    reason: str
    rule: str
    review_mode: ReviewMode = ReviewMode.AUTO


class PendingReviewItem(BaseModel):
    tool_call_id: str
    tool_name: str
    mcp_server: str
    input: dict[str, Any] = Field(default_factory=dict)
    reason: str


class InterruptRequestedData(BaseModel):
    tenant_id: str
    run_id: str
    interrupt_id: str
    reviews: list[PendingReviewItem]
    actor_kind: Literal["main_assistant", "teammate"] = "main_assistant"
    actor_id: str = "main"
    user_id: str | None = None
    teammate_id: UUID | None = None


class InterruptResolvedData(BaseModel):
    tenant_id: str
    interrupt_id: str
    action: InterruptAction
    decisions: list[ReviewDecisionData]


class ToolCallStartedData(BaseModel):
    tenant_id: str
    tool_call_id: str
    tool_name: str
    mcp_server: str
    input: dict[str, Any] = Field(default_factory=dict)
    review_result: ReviewDecision


class ToolCallCompletedData(BaseModel):
    tenant_id: str
    tool_call_id: str
    tool_name: str
    status: ToolCallStatus
    output: Any = None
    error: dict[str, Any] | None = None
    duration_ms: int = 0
    review_result: ReviewDecision


class MessageCompletedData(BaseModel):
    run_id: str
    tenant_id: str
    actor_kind: Literal["main_assistant", "teammate"] = "main_assistant"
    actor_id: str = "main"
    raw_record_refs: list[str] = Field(default_factory=list)
    role: Literal["assistant"] = "assistant"
    content: list[ContentBlock]
    status: MessageStatus = MessageStatus.COMPLETED


class SessionStatusData(BaseModel):
    tenant_id: str
    run_id: str
    status: RunState


class RunCompletedData(BaseModel):
    run_id: str
    status: RunStatus = RunStatus.COMPLETED
    actor_kind: Literal["main_assistant", "teammate"] = "main_assistant"
    actor_id: str = "main"
    teammate_id: UUID | None = None
    summary: str | None = None
    error: dict[str, Any] | None = None
    raw_record_refs: list[str] = Field(default_factory=list)
    team_task_id: str | None = None


class ErrorEventData(BaseModel):
    run_id: str
    tenant_id: str
    code: ErrorCode
    message: str


class ErrorResponse(BaseModel):
    code: ErrorCode
    message: str
    request_id: str | None = None
    details: dict[str, Any] | None = None


class ContractSchemaExporter:
    """JSON Schema snapshots for cross-language consumers (TS validation, contract tests)."""

    def export(self) -> dict[str, dict[str, Any]]:
        return {
            "sse_event.schema.json": SSEEvent.model_json_schema(),
            "event_envelope.schema.json": EventEnvelope.model_json_schema(),
            "event_receipt.schema.json": EventReceipt.model_json_schema(),
            "operation_accepted_data.schema.json": OperationAcceptedData.model_json_schema(),
            "operation_completed_data.schema.json": OperationCompletedData.model_json_schema(),
            "operation_waiting_data.schema.json": OperationWaitingData.model_json_schema(),
            "runtime_run_request.schema.json": RuntimeRunRequest.model_json_schema(),
            "runtime_resume_request.schema.json": RuntimeResumeRequest.model_json_schema(),
            "review_decision_data.schema.json": ReviewDecisionData.model_json_schema(),
            "interrupt_requested_data.schema.json": InterruptRequestedData.model_json_schema(),
            "interrupt_resolved_data.schema.json": InterruptResolvedData.model_json_schema(),
            "tool_call_started_data.schema.json": ToolCallStartedData.model_json_schema(),
            "tool_call_completed_data.schema.json": ToolCallCompletedData.model_json_schema(),
            "message_completed_data.schema.json": MessageCompletedData.model_json_schema(),
            "session_status_data.schema.json": SessionStatusData.model_json_schema(),
            "run_completed_data.schema.json": RunCompletedData.model_json_schema(),
            "error_event_data.schema.json": ErrorEventData.model_json_schema(),
            "runtime_cancel_request.schema.json": RuntimeCancelRequest.model_json_schema(),
            "manual_compact_request.schema.json": ManualCompactRequest.model_json_schema(),
            "manual_compact_response.schema.json": ManualCompactResponse.model_json_schema(),
            "run_cancelled.schema.json": RunCancelled.model_json_schema(),
            "error_response.schema.json": ErrorResponse.model_json_schema(),
            "artifact_card.schema.json": ArtifactCard.model_json_schema(),
            "mcp_error_envelope.schema.json": MCPErrorEnvelope.model_json_schema(),
            "tool_result_envelope.schema.json": ToolResultEnvelope.model_json_schema(),
            "memory_index_suggestion.schema.json": MemoryIndexSuggestion.model_json_schema(),
            "validation_completed.schema.json": ValidationCompleted.model_json_schema(),
            "hot_note_read_input.schema.json": HotNoteReadInput.model_json_schema(),
            "hot_note_update_input.schema.json": HotNoteUpdateInput.model_json_schema(),
            "hot_note_revision.schema.json": HotNoteRevision.model_json_schema(),
            "hot_note_read_output.schema.json": HotNoteReadOutput.model_json_schema(),
            "hot_note_update_output.schema.json": HotNoteUpdateOutput.model_json_schema(),
            "hot_note_history_output.schema.json": HotNoteHistoryOutput.model_json_schema(),
            "memory_index_create_input.schema.json": MemoryIndexCreateInput.model_json_schema(),
            "memory_index_revise_input.schema.json": MemoryIndexReviseInput.model_json_schema(),
            "memory_index_revision.schema.json": MemoryIndexRevision.model_json_schema(),
            "memory_index_output.schema.json": MemoryIndexOutput.model_json_schema(),
            "memory_index_query_input.schema.json": MemoryIndexQueryInput.model_json_schema(),
            "memory_index_query_output.schema.json": MemoryIndexQueryOutput.model_json_schema(),
            "declarative_memory_event.schema.json": DeclarativeMemoryEvent.model_json_schema(),
            "archive_search_input.schema.json": ArchiveSearchInput.model_json_schema(),
            "archive_search_output.schema.json": ArchiveSearchOutput.model_json_schema(),
            "archive_read_input.schema.json": ArchiveReadInput.model_json_schema(),
            "archive_read_output.schema.json": ArchiveReadOutput.model_json_schema(),
            "archive_window_input.schema.json": ArchiveWindowInput.model_json_schema(),
            "archive_window_output.schema.json": ArchiveWindowOutput.model_json_schema(),
            "archive_sql_query_input.schema.json": ArchiveSqlQueryInput.model_json_schema(),
            "archive_sql_query_output.schema.json": ArchiveSqlQueryOutput.model_json_schema(),
            "team_task.schema.json": TeamTaskView.model_json_schema(),
            "team_message.schema.json": TeamMessageView.model_json_schema(),
            "team_board.schema.json": TeamBoardView.model_json_schema(),
            "create_team_task_input.schema.json": CreateTeamTaskInput.model_json_schema(),
            "update_team_task_input.schema.json": UpdateTeamTaskInput.model_json_schema(),
            "send_team_message_input.schema.json": SendTeamMessageInput.model_json_schema(),
            "compound_filters.schema.json": CompoundFilters.model_json_schema(),
            "compound_record.schema.json": CompoundRecord.model_json_schema(),
            "search_compounds_input.schema.json": SearchCompoundsInput.model_json_schema(),
            "search_compounds_output.schema.json": SearchCompoundsOutput.model_json_schema(),
            "get_compound_input.schema.json": GetCompoundInput.model_json_schema(),
            "get_compound_output.schema.json": GetCompoundOutput.model_json_schema(),
            "import_compounds_input.schema.json": ImportCompoundsInput.model_json_schema(),
            "import_compounds_output.schema.json": ImportCompoundsOutput.model_json_schema(),
            "compute_properties_input.schema.json": ComputePropertiesInput.model_json_schema(),
            "compute_properties_output.schema.json": ComputePropertiesOutput.model_json_schema(),
            "rank_candidates_input.schema.json": RankCandidatesInput.model_json_schema(),
            "rank_candidates_output.schema.json": RankCandidatesOutput.model_json_schema(),
            "artifact_created_data.schema.json": ArtifactCreatedData.model_json_schema(),
            "skill_activation_data.schema.json": SkillActivationData.model_json_schema(),
            "corpus_record.schema.json": CorpusRecord.model_json_schema(),
            "list_corpora_output.schema.json": ListCorporaOutput.model_json_schema(),
            "knowledge_filters.schema.json": KnowledgeFilters.model_json_schema(),
            "search_knowledge_input.schema.json": SearchKnowledgeInput.model_json_schema(),
            "evidence_card.schema.json": EvidenceCard.model_json_schema(),
            "search_knowledge_output.schema.json": SearchKnowledgeOutput.model_json_schema(),
            "fetch_passage_input.schema.json": FetchPassageInput.model_json_schema(),
            "passage_detail.schema.json": PassageDetail.model_json_schema(),
            "fetch_passage_output.schema.json": FetchPassageOutput.model_json_schema(),
            "handoff_document.schema.json": HandoffDocument.model_json_schema(),
            "handoff_draft.schema.json": HandoffDraft.model_json_schema(),
            "handoff_draft_request.schema.json": HandoffDraftRequest.model_json_schema(),
            "handoff_confirmed_event.schema.json": HandoffConfirmedEvent.model_json_schema(),
            "molecule_formulation_payload.schema.json": (
                MoleculeFormulationPayload.model_json_schema()
            ),
            "formulation_material_payload.schema.json": (
                FormulationMaterialPayload.model_json_schema()
            ),
            "validate_formulation_input.schema.json": (
                ValidateFormulationInput.model_json_schema()
            ),
            "validate_formulation_output.schema.json": (
                ValidateFormulationOutput.model_json_schema()
            ),
            "find_similar_formulations_input.schema.json": (
                FindSimilarFormulationsInput.model_json_schema()
            ),
            "find_similar_formulations_output.schema.json": (
                FindSimilarFormulationsOutput.model_json_schema()
            ),
            "formulation_candidates_payload.schema.json": (
                FormulationCandidatesPayload.model_json_schema()
            ),
            "list_templates_output.schema.json": ListTemplatesOutput.model_json_schema(),
            "render_experiment_plan_input.schema.json": (
                RenderExperimentPlanInput.model_json_schema()
            ),
            "render_experiment_plan_output.schema.json": (
                RenderExperimentPlanOutput.model_json_schema()
            ),
            "experiment_plan_payload.schema.json": (ExperimentPlanPayload.model_json_schema()),
            "experiment_planning_payload.schema.json": (
                ExperimentPlanningReportPayload.model_json_schema()
            ),
            "interface_descriptor.schema.json": InterfaceDescriptor.model_json_schema(),
            "presentation_record.schema.json": PresentationRecord.model_json_schema(),
            "generate_interface_input.schema.json": GenerateInterfaceInput.model_json_schema(),
            "generate_interface_output.schema.json": GenerateInterfaceOutput.model_json_schema(),
            "interface_generated_data.schema.json": (
                InterfaceGeneratedData.model_json_schema()
            ),
        }


SchemaExporter = ContractSchemaExporter()


__all__ = [
    "ActorKind",
    "DeclarativeToolEvent",
    "DomainDeclarations",
    "MemoryIndexSuggestion",
    "ToolResultEnvelope",
    "ValidationCompleted",
    "DeclarativeMemoryEvent",
    "ArchiveReadInput",
    "ArchiveReadOutput",
    "ArchiveRecordHit",
    "ArchiveSearchInput",
    "ArchiveSearchOutput",
    "ArchiveSqlQueryInput",
    "ArchiveSqlQueryOutput",
    "ArchiveWindowInput",
    "ArchiveWindowOutput",
    "MemoryIndexCreateInput",
    "MemoryIndexListOutput",
    "MemoryIndexOutput",
    "MemoryIndexQueryInput",
    "MemoryIndexQueryOutput",
    "MemoryIndexReference",
    "MemoryIndexReviseInput",
    "MemoryIndexRevision",
    "HotNoteContent",
    "HotNoteHistoryInput",
    "HotNoteHistoryOutput",
    "HotNoteReadInput",
    "HotNoteReadOutput",
    "HotNoteRevision",
    "HotNoteUpdateInput",
    "HotNoteUpdateOutput",
    "SCHEMA_VERSION",
    "SUPPORTED_PROPERTIES",
    "ValidateAndPublishFormulationOutput",
    "ArtifactValidationState",
    "ValidationIssue",
    "ValidationReport",
    "ValidationScope",
    "ValidationStatus",
    "CreateTeamTaskInput",
    "SendTeamMessageInput",
    "TeamAdjustmentInput",
    "TeamBoardView",
    "TeamMessageView",
    "TeamTaskView",
    "UpdateTeamTaskInput",
    "CreateTeammateInput",
    "CreateTeammateOutput",
    "TeammateBudget",
    "TeammateCancelRequest",
    "TeammateRunRequest",
    "TeammateStatus",
    "TeammateSuggestion",
    "TeammateView",
    "ArtifactCard",
    "ArtifactCreatedData",
    "ArtifactPayloadError",
    "ArtifactPayloadRules",
    "ArtifactPayloadViolation",
    "ArtifactType",
    "ExperimentPlanningReportPayload",
    "ObjectiveConstraint",
    "PlanningSection",
    "QuotedMetric",
    "RunReference",
    "SubmitExperimentPlanningReportOutput",
    "ValidateExperimentPlanningReportOutput",
    "AMOUNT_MIN",
    "CANDIDATE_RANK_MIN",
    "DURATION_MIN_FLOOR",
    "RATIO_MAX",
    "RATIO_MIN",
    "STEP_ORDER_MIN",
    "TOP_K_MAX",
    "TOP_K_MIN",
    "ComputePropertiesInput",
    "ComputePropertiesOutput",
    "ConformerAtom",
    "ConformerBond",
    "ConformerError",
    "ExcludedCandidate",
    "MoleculeConformer",
    "MoleculeProperties",
    "RankCandidate",
    "RankCandidatesInput",
    "RankCandidatesOutput",
    "RankCriteria",
    "RankedCandidate",
    "PropertySource",
    "SkillActivationData",
    "MAX_HANDOFF_DEPTH",
    "STAGE_ORDER",
    "FormulationCandidateRecord",
    "FormulationCandidatesPayload",
    "FormulationComponent",
    "FormulationComponentInput",
    "FormulationMaterialPayload",
    "FormulationSpec",
    "FormulationSpecQuery",
    "FormulationValidationReport",
    "FindSimilarFormulationsInput",
    "FindSimilarFormulationsOutput",
    "RuleSeverity",
    "SimilarFormulationRecord",
    "ValidateFormulationInput",
    "ValidateFormulationOutput",
    "ValidationFinding",
    "HandoffCandidate",
    "HandoffConfirmedEvent",
    "HandoffDocument",
    "HandoffDraft",
    "HandoffDraftContextReport",
    "HandoffDraftOutput",
    "HandoffDraftRequest",
    "HandoffPayloadValidator",
    "HandoffStatus",
    "MoleculeFormulationPayload",
    "StageChain",
    "CompoundFilters",
    "CompoundRecord",
    "ContentBlock",
    "CorpusRecord",
    "CorpusVisibility",
    "ErrorCode",
    "EventActor",
    "EventEnvelope",
    "EventReceipt",
    "OperationAcceptedData",
    "OperationCompletedData",
    "OperationCompletionRequest",
    "OperationWaitingData",
    "OperationWakeup",
    "ErrorEventData",
    "ErrorResponse",
    "EvidenceCard",
    "FetchPassageInput",
    "FetchPassageOutput",
    "GetCompoundInput",
    "GetCompoundOutput",
    "ImportCompoundsInput",
    "ImportCompoundsOutput",
    "InterruptAction",
    "InterruptRequestedData",
    "InterruptResolvedData",
    "InterruptResponse",
    "KnowledgeFilters",
    "ListCorporaOutput",
    "MCPError",
    "MCPErrorCode",
    "MCPErrorEnvelope",
    "MessageCompletedData",
    "MessageStatus",
    "NumericRange",
    "PassageDetail",
    "PassageLocator",
    "PendingReviewItem",
    "ReviewDecision",
    "ReviewDecisionData",
    "ReviewMode",
    "RunAccepted",
    "RunCancelled",
    "RunCompletedData",
    "RunState",
    "RunStatus",
    "ManualCompactRequest",
    "ManualCompactResponse",
    "RuntimeCancelRequest",
    "RuntimeMessage",
    "RuntimeResumeRequest",
    "RuntimeRunRequest",
    "SSEEvent",
    "SearchCompoundsInput",
    "SearchCompoundsOutput",
    "SearchKnowledgeInput",
    "SearchKnowledgeOutput",
    "SSEEventType",
    "SchemaExporter",
    "SessionStatusData",
    "SourceType",
    "ToolCallCompletedData",
    "ToolCallStartedData",
    "ToolCallStatus",
    "BillOfMaterialsItem",
    "ExperimentPlanPayload",
    "ExperimentPlanSection",
    "ExperimentStep",
    "ListTemplatesOutput",
    "RenderExperimentPlanInput",
    "RenderExperimentPlanOutput",
    "TemplateParameter",
    "TemplateSummary",
    "INTERFACE_KIND",
    "INTERFACE_LIBRARY",
    "INTERFACE_LIBRARY_VERSION",
    "INTERFACE_PROGRAM_DOWNGRADE_CHARS",
    "INTERFACE_PROGRAM_MAX_CHARS",
    "INTERFACE_SCHEMA_VERSION",
    "INTERFACE_TOOL_NAME",
    "GenerateInterfaceInput",
    "GenerateInterfaceOutput",
    "InterfaceDescriptor",
    "InterfaceSurface",
    "InterfaceGeneratedData",
    "PresentationDecision",
    "PresentationRecord",
]
