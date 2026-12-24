import type {
  Artifact,
  ArtifactType,
  HotNote,
  ContentBlock,
  InterruptAction,
  InterruptRequestedData,
  InterruptResolvedData,
  MemoryIndexRevision,
  Message,
  PendingReviewItem,
  ReviewDecision,
  ReviewDecisionData,
  ReviewMode,
  RunState,
  SSEEvent,
  ToolCallCompletedData,
  ToolCallStartedData,
} from "@sextans/api-client";
import { RATE_LIMITED_MESSAGE } from "./domain";
import { mcpServerForTool } from "./toolNames";

export interface ReviewRecord {
  toolCallId: string;
  toolName: string;
  mcpServer: string;
  input: Record<string, unknown>;
  decision: ReviewDecision;
  reason: string;
  rule: string;
  reviewMode: ReviewMode;
  status: "reviewed" | "running" | "success" | "error";
  output?: unknown;
  error?: unknown;
  durationMs?: number;
}

export interface PendingInterrupt {
  interruptId: string;
  runId: string;
  reviews: PendingReviewItem[];
  actorKind: "main_assistant" | "teammate";
  actorId: string;
  version?: number;
}

export interface ConfirmationResolution {
  args?: Record<string, unknown>;
  edits?: Record<string, Record<string, unknown>>;
  expectedVersion?: number;
}

export interface ResolvedInterrupt {
  interruptId: string;
  action: InterruptAction;
}

export interface MemorySuggestion {
  id: string;
  suggestionId: string;
  state: "pending" | "accepted" | "ignored";
  reason: string;
  summary: string;
  tags: string[];
  operation: { tool_name: string; tool_call_id: string };
  rawRecordRefs: string[];
}

export interface StreamState {
  messages: Message[];
  artifacts: Artifact[];
  activeSkills: string[];
  streamingText: string | null;
  error: string | null;
  reviews: ReviewRecord[];
  pendingInterrupt: PendingInterrupt | null;
  pendingInterrupts: PendingInterrupt[];
  lastResolvedInterrupt: ResolvedInterrupt | null;
  runState: RunState;
  hotNote: HotNote | null;
  memoryIndexes: MemoryIndexRevision[];
  declarations: MemorySuggestion[];
  waitingOperationIds: string[];
  processedOperationIds?: string[];
}

export const emptyStreamState: StreamState = {
  messages: [],
  artifacts: [],
  activeSkills: [],
  streamingText: null,
  error: null,
  reviews: [],
  pendingInterrupt: null,
  pendingInterrupts: [],
  lastResolvedInterrupt: null,
  runState: "idle",
  hotNote: null,
  memoryIndexes: [],
  declarations: [],
  waitingOperationIds: [],
};

function applySessionStatus(state: StreamState, data: Record<string, unknown>): StreamState {
  const status = data.status;
  if (
    status === "idle" || status === "running" || status === "interrupted" ||
    status === "waiting" || status === "cancelled" || status === "archive_failed"
  ) {
    return { ...state, runState: status };
  }
  return state;
}

function upsertReview(reviews: ReviewRecord[], next: ReviewRecord): ReviewRecord[] {
  const index = reviews.findIndex((item) => item.toolCallId === next.toolCallId);
  if (index === -1) return [...reviews, next];
  return reviews.map((item, i) => (i === index ? { ...item, ...next } : item));
}

function reviewFromDecision(data: ReviewDecisionData): ReviewRecord {
  return {
    toolCallId: data.tool_call_id,
    toolName: data.tool_name,
    mcpServer: data.mcp_server,
    input: data.input ?? {},
    decision: data.decision,
    reason: data.reason,
    rule: data.rule,
    reviewMode: data.review_mode,
    status: data.decision === "deny" ? "error" : "reviewed",
  };
}

function applyReviewDecided(state: StreamState, data: ReviewDecisionData): StreamState {
  return { ...state, reviews: upsertReview(state.reviews, reviewFromDecision(data)) };
}

function applyToolCallStarted(state: StreamState, data: ToolCallStartedData): StreamState {
  const existing = state.reviews.find((item) => item.toolCallId === data.tool_call_id);
  const next: ReviewRecord = {
    toolCallId: data.tool_call_id,
    toolName: data.tool_name,
    mcpServer: data.mcp_server,
    input: data.input ?? {},
    decision: existing?.decision ?? data.review_result,
    reason: existing?.reason ?? "",
    rule: existing?.rule ?? "",
    reviewMode: existing?.reviewMode ?? "auto",
    status: "running",
  };
  return { ...state, reviews: upsertReview(state.reviews, next) };
}

function applyToolCallCompleted(state: StreamState, data: ToolCallCompletedData): StreamState {
  const existing = state.reviews.find((item) => item.toolCallId === data.tool_call_id);
  const next: ReviewRecord = {
    toolCallId: data.tool_call_id,
    toolName: data.tool_name,
    mcpServer: existing?.mcpServer ?? mcpServerForTool(data.tool_name),
    input: existing?.input ?? {},
    decision: existing?.decision ?? data.review_result,
    reason: existing?.reason ?? "",
    rule: existing?.rule ?? "",
    reviewMode: existing?.reviewMode ?? "auto",
    status: data.status === "success" ? "success" : "error",
    output: data.output,
    error: data.error,
    durationMs: data.duration_ms,
  };
  return { ...state, reviews: upsertReview(state.reviews, next) };
}

function applyInterruptRequested(state: StreamState, data: InterruptRequestedData): StreamState {
  const interrupt: PendingInterrupt = {
    interruptId: data.interrupt_id,
    runId: data.run_id,
    reviews: data.reviews ?? [],
    actorKind: data.actor_kind ?? "main_assistant",
    actorId: data.actor_id ?? "main",
    version: 1,
  };
  const pendingInterrupts = [
    ...state.pendingInterrupts.filter((item) => item.interruptId !== interrupt.interruptId),
    interrupt,
  ];
  return {
    ...state,
    runState: "interrupted",
    pendingInterrupt: pendingInterrupts[0] ?? null,
    pendingInterrupts,
  };
}

function applyInterruptResolved(state: StreamState, data: InterruptResolvedData): StreamState {
  let reviews = state.reviews;
  for (const decision of data.decisions ?? []) {
    reviews = upsertReview(reviews, {
      ...reviewFromDecision(decision),
      status: decision.decision === "deny" ? "error" : "reviewed",
    });
  }
  const pendingInterrupts = state.pendingInterrupts.filter(
    (item) => item.interruptId !== data.interrupt_id,
  );
  return {
    ...state,
    reviews,
    pendingInterrupt: pendingInterrupts[0] ?? null,
    pendingInterrupts,
    runState: pendingInterrupts.length > 0 ? "interrupted" : "running",
    lastResolvedInterrupt: { interruptId: data.interrupt_id, action: data.action },
  };
}

function applyArtifactCreated(state: StreamState, event: SSEEvent): StreamState {
  const data = event.data;
  const artifactId = typeof data.artifact_id === "string" ? data.artifact_id : "";
  if (!artifactId) return state;
  if (state.artifacts.some((item) => item.id === artifactId)) return state;
  const artifact: Artifact = {
    id: artifactId,
    tenant_id: typeof data.tenant_id === "string" ? data.tenant_id : "",
    session_id: event.session_id,
    artifact_type: (typeof data.artifact_type === "string"
      ? data.artifact_type
      : "molecule_candidates") as ArtifactType,
    title: typeof data.title === "string" ? data.title : "产物",
    summary: typeof data.summary === "string" ? data.summary : "",
    payload:
      data.payload && typeof data.payload === "object"
        ? (data.payload as Record<string, unknown>)
        : {},
    refs: Array.isArray(data.refs) ? data.refs.filter((ref): ref is string => typeof ref === "string") : [],
    revision: typeof data.revision === "number" ? data.revision : 1,
    supersedes_artifact_id:
      typeof data.supersedes_artifact_id === "string" ? data.supersedes_artifact_id : null,
    status: "pending_review",
    created_at: event.created_at,
  };
  return { ...state, artifacts: [...state.artifacts, artifact] };
}

function applySkillEvent(
  state: StreamState,
  type: "skill.activated" | "skill.deactivated",
  data: Record<string, unknown>,
): StreamState {
  const skillId = typeof data.skill_id === "string" ? data.skill_id : "";
  if (Array.isArray(data.active_skills)) {
    const activeSkills = data.active_skills.filter(
      (item): item is string => typeof item === "string",
    );
    return { ...state, activeSkills };
  }
  if (!skillId) return state;
  if (type === "skill.activated") {
    return state.activeSkills.includes(skillId)
      ? state
      : { ...state, activeSkills: [...state.activeSkills, skillId] };
  }
  return { ...state, activeSkills: state.activeSkills.filter((item) => item !== skillId) };
}

function applyHotNoteUpdated(state: StreamState, event: SSEEvent): StreamState {
  const raw = event.data.note;
  if (!raw || typeof raw !== "object") return state;
  const note = raw as HotNote["note"];
  const version = typeof event.data.version === "number" ? event.data.version : note?.version;
  if (!note || typeof version !== "number") return state;
  if (state.hotNote && version < state.hotNote.version) return state;
  return {
    ...state,
    hotNote: {
      schema_version: "1",
      ok: true,
      session_id: event.session_id,
      version,
      note: { ...note, provenance: "agent_summary" },
    },
  };
}


function applyMemoryIndexUpdated(state: StreamState, event: SSEEvent): StreamState {
  const raw = event.data.index;
  if (!raw || typeof raw !== "object") return state;
  const index = raw as MemoryIndexRevision;
  if (typeof index.index_id !== "string" || typeof index.version !== "number") return state;
  if (index.session_id !== event.session_id || index.version < 1) return state;
  const existing = state.memoryIndexes.find((item) => item.index_id === index.index_id);
  if (existing && existing.version >= index.version) return state;
  return {
    ...state,
    memoryIndexes: existing
      ? state.memoryIndexes.map((item) => item.index_id === index.index_id ? index : item)
      : [...state.memoryIndexes, index],
  };
}

function applyMemorySuggestion(state: StreamState, event: SSEEvent): StreamState {
  const data = event.data;
  if (typeof data.suggestion_id !== "string" || typeof data.event_id !== "string") return state;
  if (state.declarations.some((item) => item.suggestionId === data.suggestion_id)) return state;
  const operation = data.operation && typeof data.operation === "object"
    ? data.operation as Record<string, unknown> : {};
  return { ...state, declarations: [...state.declarations, {
    id: data.event_id, suggestionId: data.suggestion_id, state: "pending",
    reason: typeof data.reason === "string" ? data.reason : "",
    summary: typeof data.summary === "string" ? data.summary : "",
    tags: Array.isArray(data.tags) ? data.tags.filter((item): item is string => typeof item === "string") : [],
    operation: { tool_name: String(operation.tool_name ?? ""), tool_call_id: String(operation.tool_call_id ?? "") },
    rawRecordRefs: Array.isArray(data.raw_record_refs) ? data.raw_record_refs.filter((item): item is string => typeof item === "string") : [],
  }] };
}

function applyMemoryDecision(state: StreamState, event: SSEEvent): StreamState {
  const data = event.data;
  if (typeof data.suggestion_id !== "string") return state;
  const decision = data.state === "accepted" ? "accepted" : data.state === "ignored" ? "ignored" : null;
  if (!decision) return state;
  return { ...state, declarations: state.declarations.map((item) =>
    item.suggestionId === data.suggestion_id ? { ...item, state: decision } : item,
  ) };
}

export function applyStreamEvent(state: StreamState, event: SSEEvent): StreamState {
  switch (event.type) {
    case "message.delta": {
      const delta = typeof event.data.delta === "string" ? event.data.delta : "";
      return { ...state, streamingText: (state.streamingText ?? "") + delta, error: null };
    }
    case "message.completed": {
      const blocks = Array.isArray(event.data.content)
        ? (event.data.content as ContentBlock[])
        : [];
      const status = event.data.status === "cancelled" ? "cancelled" : "completed";
      if (state.messages.some((item) => item.event_id === event.id)) {
        return { ...state, streamingText: null, error: null };
      }
      const last = state.messages[state.messages.length - 1];
      const message: Message = {
        id: `stream-${event.id}`,
        session_id: event.session_id,
        seq: last ? last.seq + 1 : 1,
        role: "assistant",
        content: blocks,
        artifact_refs: [],
        skill_activations: [],
        status,
        event_id: event.id,
        created_at: event.created_at,
      };
      return {
        ...state,
        messages: [...state.messages, message],
        streamingText: null,
        error: null,
      };
    }
    case "operation.started": {
      const data = event.data;
      const review = {
        toolCallId: String(data.tool_call_id), toolName: String(data.tool_name),
        mcpServer: "mcp", input: {}, decision: "allow" as const,
        reason: "操作已提交，等待完成", rule: "async_operation", reviewMode: "auto" as const,
        status: "running" as const, output: { operation_id: data.operation_id },
      };
      return { ...state, reviews: upsertReview(state.reviews, review) };
    }
    case "operation.waiting": {
      const ids = Array.isArray(event.data.operation_ids) ? event.data.operation_ids.filter((item): item is string => typeof item === "string") : [];
      return { ...state, runState: "waiting", waitingOperationIds: ids };
    }
    case "operation.completed": {
      const data = event.data;
      const operationId = String(data.operation_id ?? "");
      if (state.processedOperationIds?.includes(operationId)) return state;
      const failed = data.status !== "completed";
      const next = {
        toolCallId: String(data.tool_call_id), toolName: String(data.tool_name),
        mcpServer: "mcp", input: {}, decision: "allow" as const,
        reason: failed ? "操作失败" : "操作已完成，正在恢复助手", rule: "async_operation",
        reviewMode: "auto" as const, status: failed ? "error" as const : "success" as const,
        output: data.output, error: data.error ?? undefined,
      };
      const waitingOperationIds = state.waitingOperationIds.filter((id) => id !== operationId);
      return {
        ...state, reviews: upsertReview(state.reviews, next), waitingOperationIds,
        processedOperationIds: [...(state.processedOperationIds ?? []), operationId],
        runState: state.pendingInterrupts.length > 0 ? "interrupted" : "running",
      };
    }
    case "session.status":
      return applySessionStatus(state, event.data);
    case "run.completed":
      if (event.data.actor_kind === "teammate") {
        return { ...state, runState: state.pendingInterrupts.length > 0 ? "interrupted" : state.runState };
      }
      return { ...state, runState: event.data.status === "waiting" ? "waiting" : "idle" };
    case "review.decided":
      return applyReviewDecided(state, event.data as unknown as ReviewDecisionData);
    case "tool_call.started":
      return applyToolCallStarted(state, event.data as unknown as ToolCallStartedData);
    case "tool_call.completed":
      return applyToolCallCompleted(state, event.data as unknown as ToolCallCompletedData);
    case "interrupt.requested":
      return applyInterruptRequested(state, event.data as unknown as InterruptRequestedData);
    case "interrupt.resolved":
      return applyInterruptResolved(state, event.data as unknown as InterruptResolvedData);
    case "memory.hot_note.updated":
      return applyHotNoteUpdated(state, event);
    case "memory.index.suggested":
      return applyMemorySuggestion(state, event);
    case "memory.index.decided":
      return applyMemoryDecision(state, event);
    case "memory.index.created":
    case "memory.index.revised":
      return applyMemoryIndexUpdated(state, event);
    case "artifact.created":
      return applyArtifactCreated(state, event);
    case "skill.activated":
    case "skill.deactivated":
      return applySkillEvent(state, event.type, event.data);
    case "error": {
      const message =
        event.data.code === "RATE_LIMITED"
          ? RATE_LIMITED_MESSAGE
          : typeof event.data.message === "string"
            ? event.data.message
            : "回复生成失败，请重试";
      return { ...state, streamingText: null, error: message, runState: "idle" };
    }
    default:
      return state;
  }
}

export function messageText(message: Message): string {
  return message.content.map((block) => block.text).join("");
}

export function applyTeamBoardEvent<T extends { id: string; version: number }>(
  tasks: T[],
  event: { data?: Record<string, unknown> },
): T[] {
  const task = event.data?.task as T | undefined;
  if (!task?.id || typeof task.version !== "number") return tasks;
  const existing = tasks.find((item) => item.id === task.id);
  if (existing && existing.version > task.version) return tasks;
  return existing
    ? tasks.map((item) => (item.id === task.id ? task : item))
    : [...tasks, task];
}
