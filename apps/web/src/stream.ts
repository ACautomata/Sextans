import type {
  Artifact,
  ArtifactType,
  ContentBlock,
  InterfaceGeneratedData,
  InterruptAction,
  InterruptRequestedData,
  InterruptResolvedData,
  MemoryCard,
  Message,
  PendingConfirmation,
  PendingReviewItem,
  ReviewDecision,
  ReviewDecisionData,
  ReviewMode,
  RunState,
  Session,
  SSEEvent,
  TeamBoard,
  ToolCallCompletedData,
  ToolCallStartedData,
} from "@sextans/api-client";
import { actorLabel, displayTitle, limitMessage } from "./domain";
import { mcpServerForTool } from "./toolNames";
import type { GeneratedInterfaceRecord } from "./generative-ui/types";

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

export type ActivityKind =
  | "team"
  | "teammate"
  | "waiting"
  | "cancel"
  | "memory"
  | "failure"
  | "tool"
  | "review";

export interface ActivityEntry {
  id: string;
  kind: ActivityKind;
  actorKind: "main_assistant" | "teammate" | "user" | "system";
  actorId: string;
  title: string;
  detail: string;
  raw: Record<string, unknown>;
  createdAt: string;
}

export interface RunActor {
  actorKind: "main_assistant" | "teammate";
  actorId: string;
}

export interface StreamCollaborationState {
  activities: ActivityEntry[];
  teammateStreaming: Record<string, string>;
  teammateRunIds: Record<string, string>;
  runActors: Record<string, RunActor>;
  lastEventCursor: string | null;
  lastEventType: string | null;
  streamingRunId: string | null;
}

export interface ContextUsage {
  tokens: number;
  inputBudgetTokens: number;
  triggerFraction: number;
  tailFraction: number;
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
  memoryCards: MemoryCard[];
  declarations: MemorySuggestion[];
  interfaces: GeneratedInterfaceRecord[];
  waitingOperationIds: string[];
  processedOperationIds?: string[];
  contextUsage: ContextUsage | null;
  collaboration: StreamCollaborationState;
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
  memoryCards: [],
  declarations: [],
  interfaces: [],
  waitingOperationIds: [],
  contextUsage: null,
  collaboration: {
    activities: [],
    teammateStreaming: {},
    teammateRunIds: {},
    runActors: {},
    lastEventCursor: null,
    lastEventType: null,
    streamingRunId: null,
  },
};

function parseCursor(value: string | null | undefined): [number, number] | null {
  if (!value) return null;
  const match = /^(\d+)(?:-(\d+))?$/.exec(value);
  if (!match) return null;
  return [Number(match[1]), Number(match[2] ?? 0)];
}

function compareCursor(left: [number, number], right: [number, number]): number {
  if (left[0] !== right[0]) return left[0] < right[0] ? -1 : 1;
  if (left[1] !== right[1]) return left[1] < right[1] ? -1 : 1;
  return 0;
}

export function isNewerCursor(value: string, previous: string | null): boolean {
  const next = parseCursor(value);
  const last = parseCursor(previous);
  return !!next && (!last || compareCursor(next, last) > 0);
}

export function cursorOf(event: SSEEvent): string | null {
  if (event.cursor && parseCursor(event.cursor)) return event.cursor;
  return parseCursor(event.id) ? event.id : null;
}

function withCursor(state: StreamState, event: SSEEvent, cursor: string | null): StreamState {
  if (!cursor) return state;
  if (
    state.collaboration.lastEventCursor === cursor &&
    state.collaboration.lastEventType === event.type
  ) {
    return state;
  }
  return {
    ...state,
    collaboration: {
      ...state.collaboration,
      lastEventCursor: cursor,
      lastEventType: event.type,
    },
  };
}

function finiteNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function contextUsageFromEvent(data: Record<string, unknown>): ContextUsage | null {
  const tokens = finiteNumber(data.tokens);
  const inputBudgetTokens = finiteNumber(data.input_budget_tokens);
  const triggerFraction = finiteNumber(data.trigger_fraction);
  const tailFraction = finiteNumber(data.tail_fraction);
  if (tokens === null || tokens < 0) return null;
  if (inputBudgetTokens === null || inputBudgetTokens <= 0) return null;
  if (triggerFraction === null || triggerFraction <= 0) return null;
  if (tailFraction === null || tailFraction <= 0) return null;
  return { tokens, inputBudgetTokens, triggerFraction, tailFraction };
}

function asText(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

// A board entry has different envelope IDs in the snapshot and the SSE feed.
function boardEntryKey(entry: ActivityEntry): string | null {
  if (entry.kind === "teammate") {
    const message = asRecord(entry.raw.message);
    if (message?.id) return `message:${message.id}`;
  } else if (entry.kind === "team") {
    const task = asRecord(entry.raw.task);
    if (task?.id && task.version) return `task:${task.id}:v${task.version}`;
  }
  return null;
}

function appendActivity(state: StreamState, entry: ActivityEntry): StreamState {
  const key = boardEntryKey(entry);
  if (state.collaboration.activities.some((item) =>
    item.id === entry.id || (key !== null && boardEntryKey(item) === key),
  )) return state;
  return {
    ...state,
    collaboration: {
      ...state.collaboration,
      activities: [...state.collaboration.activities, entry],
    },
  };
}

function activityId(event: SSEEvent, suffix = ""): string {
  const base = event.cursor ?? event.id;
  return suffix ? `event:${base}:${event.type}:${suffix}` : `event:${base}:${event.type}`;
}

function activityEntry(
  event: SSEEvent,
  fields: Pick<ActivityEntry, "kind" | "actorKind" | "actorId" | "title" | "detail">,
  suffix = "",
): ActivityEntry {
  // The runtime emits error, session.status and run.completed for one failure.
  // Keep background operation failures independent even when their run matches.
  const runId = asText(event.data.run_id);
  const runFailure = fields.kind === "failure" && runId &&
    (event.type === "error" || event.type === "run.completed");
  return {
    id: runFailure
      ? `failure:${JSON.stringify([fields.actorKind, fields.actorId, runId])}`
      : activityId(event, suffix),
    ...fields,
    raw: event.data,
    createdAt: event.created_at,
  };
}

function actorFor(
  data: Record<string, unknown>,
  collaboration: StreamCollaborationState,
  runId: string | null,
): RunActor {
  const known = runId ? collaboration.runActors[runId] : undefined;
  const explicitKind =
    data.actor_kind === "teammate"
      ? "teammate"
      : data.actor_kind === "main_assistant"
        ? "main_assistant"
        : null;
  const explicitId = asText(data.actor_id);
  return {
    actorKind: explicitKind ?? known?.actorKind ?? "main_assistant",
    actorId: explicitId || known?.actorId || "main",
  };
}

function withRunActor(
  state: StreamState,
  runId: string | null,
  actor: RunActor,
  explicit: boolean,
): StreamState {
  if (!runId || !explicit) return state;
  const existing = state.collaboration.runActors[runId];
  if (
    existing &&
    existing.actorKind === actor.actorKind &&
    existing.actorId === actor.actorId
  ) {
    return state;
  }
  return {
    ...state,
    collaboration: {
      ...state.collaboration,
      runActors: { ...state.collaboration.runActors, [runId]: actor },
    },
  };
}

function hasExplicitActor(data: Record<string, unknown>): boolean {
  return data.actor_kind === "teammate" || data.actor_kind === "main_assistant" || Boolean(data.actor_id);
}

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

function withPendingInterrupts(state: StreamState, pendingInterrupts: PendingInterrupt[]): StreamState {
  // A teammate waits independently. Only a main gate can block the main conversation.
  return {
    ...state,
    pendingInterrupt: pendingInterrupts[0] ?? null,
    pendingInterrupts,
    runState: pendingInterrupts.some((item) => item.actorKind === "main_assistant")
      ? "interrupted"
      : state.runState,
  };
}

function applyInterruptRequested(state: StreamState, data: InterruptRequestedData): StreamState {
  const incoming: PendingInterrupt = {
    interruptId: data.interrupt_id,
    runId: data.run_id,
    reviews: data.reviews ?? [],
    actorKind: data.actor_kind ?? "main_assistant",
    actorId: data.actor_id ?? "main",
    version: typeof (data as unknown as { version?: unknown }).version === "number"
      ? (data as unknown as { version: number }).version
      : 1,
  };
  const existing = state.pendingInterrupts.find(
    (item) => item.interruptId === incoming.interruptId,
  );
  if (existing && (existing.version ?? 1) >= (incoming.version ?? 1)) return state;
  const pendingInterrupts = existing
    ? state.pendingInterrupts.map((item) =>
        item.interruptId === incoming.interruptId ? incoming : item,
      )
    : [...state.pendingInterrupts, incoming];
  return withPendingInterrupts(state, pendingInterrupts);
}

export function removePendingInterrupt(
  state: StreamState,
  interruptId: string,
  expectedVersion?: number,
): StreamState {
  const target = state.pendingInterrupts.find((item) => item.interruptId === interruptId);
  if (!target || (expectedVersion !== undefined && expectedVersion !== target.version)) return state;
  const resumed = target.actorKind === "main_assistant" && state.runState === "interrupted";
  return withPendingInterrupts(
    resumed ? { ...state, runState: "running" } : state,
    state.pendingInterrupts.filter((item) => item !== target),
  );
}

function applyInterruptResolved(state: StreamState, data: InterruptResolvedData): StreamState {
  let reviews = state.reviews;
  for (const decision of data.decisions ?? []) {
    reviews = upsertReview(reviews, {
      ...reviewFromDecision(decision),
      status: decision.decision === "deny" ? "error" : "reviewed",
    });
  }
  return {
    ...removePendingInterrupt(state, data.interrupt_id),
    reviews,
    lastResolvedInterrupt: { interruptId: data.interrupt_id, action: data.action },
  };
}

function applyArtifactCreated(state: StreamState, event: SSEEvent): StreamState {
  const data = event.data;
  const artifactId = typeof data.artifact_id === "string" ? data.artifact_id : "";
  if (!artifactId) return state;
  const toolCallId = typeof data.tool_call_id === "string" ? data.tool_call_id : null;
  const existingIndex = state.artifacts.findIndex((item) => item.id === artifactId);
  if (existingIndex !== -1) {
    const existing = state.artifacts[existingIndex];
    if (!toolCallId || existing.tool_call_id) return state;
    return {
      ...state,
      artifacts: state.artifacts.map((item, i) =>
        i === existingIndex ? { ...item, tool_call_id: toolCallId } : item,
      ),
    };
  }
  const validationState =
    data.validation_state === "verified" ||
    data.validation_state === "failed" ||
    data.validation_state === "indeterminate" ||
    data.validation_state === "unverified"
      ? data.validation_state
      : undefined;
  const validationSource =
    data.validation && typeof data.validation === "object" && !Array.isArray(data.validation)
      ? data.validation
      : data.validation_report && typeof data.validation_report === "object" && !Array.isArray(data.validation_report)
        ? data.validation_report
        : null;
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
    ...(validationState ? { validation_state: validationState } : {}),
    ...(validationSource ? { validation_report: validationSource as Record<string, unknown> } : {}),
    tool_call_id: toolCallId,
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

const MEMORY_CARD_KIND_ORDER = [
  "goal",
  "hotspot",
  "hypothesis",
  "question",
  "retrieval_manual",
  "sql_template",
  "note",
  "bookmark",
] as const;

function memoryCardFrom(value: unknown): MemoryCard | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  if (typeof raw.card_id !== "string" || typeof raw.key !== "string") return null;
  if (typeof raw.version !== "number" || typeof raw.session_id !== "string") return null;
  return raw as unknown as MemoryCard;
}

function sortedMemoryCards(cards: MemoryCard[]): MemoryCard[] {
  return [...cards].sort((left, right) => {
    if (left.pinned !== right.pinned) return left.pinned ? -1 : 1;
    const kindOrder =
      MEMORY_CARD_KIND_ORDER.indexOf(left.kind as (typeof MEMORY_CARD_KIND_ORDER)[number]) -
      MEMORY_CARD_KIND_ORDER.indexOf(right.kind as (typeof MEMORY_CARD_KIND_ORDER)[number]);
    if (kindOrder !== 0) return kindOrder;
    return left.key.localeCompare(right.key);
  });
}

function cardActorKind(card: MemoryCard): "main_assistant" | "teammate" {
  return card.actor_kind === "teammate" ? "teammate" : "main_assistant";
}

function applyMemoryCardWritten(state: StreamState, event: SSEEvent): StreamState {
  const card = memoryCardFrom(event.data.card);
  if (!card || card.session_id !== event.session_id || card.state !== "active") return state;
  const superseded =
    typeof event.data.superseded_card_id === "string" ? event.data.superseded_card_id : null;
  const remaining = state.memoryCards.filter((item) =>
    item.card_id !== card.card_id &&
    item.key !== card.key &&
    (superseded === null || item.card_id !== superseded),
  );
  const next: StreamState = {
    ...state,
    memoryCards: sortedMemoryCards([...remaining, card]),
  };
  return appendActivity(
    next,
    activityEntry(
      event,
      {
        kind: "memory",
        actorKind: cardActorKind(card),
        actorId: card.actor_id || "main",
        title: "记忆卡片已写入",
        detail: `${card.key}，版本 ${card.version}，${card.pinned ? "已置顶" : "未置顶"}`,
      },
      card.card_id,
    ),
  );
}

function applyMemoryCardTombstoned(state: StreamState, event: SSEEvent): StreamState {
  const card = memoryCardFrom(event.data.card);
  if (!card || card.session_id !== event.session_id) return state;
  const forgotten =
    typeof event.data.forgotten_card_id === "string" ? event.data.forgotten_card_id : null;
  const next: StreamState = {
    ...state,
    memoryCards: state.memoryCards.filter((item) =>
      item.key !== card.key &&
      item.card_id !== card.card_id &&
      (forgotten === null || item.card_id !== forgotten),
    ),
  };
  return appendActivity(
    next,
    activityEntry(
      event,
      {
        kind: "memory",
        actorKind: cardActorKind(card),
        actorId: card.actor_id || "main",
        title: "记忆卡片已遗忘",
        detail: `${card.key} 正文不再返回、检索或注入`,
      },
      card.card_id,
    ),
  );
}

function applyMemorySuggestion(state: StreamState, event: SSEEvent): StreamState {
  const data = event.data;
  if (typeof data.suggestion_id !== "string" || typeof data.event_id !== "string") return state;
  if (state.declarations.some((item) => item.suggestionId === data.suggestion_id)) return state;
  const operation = data.operation && typeof data.operation === "object"
    ? data.operation as Record<string, unknown> : {};
  const next: StreamState = { ...state, declarations: [...state.declarations, {
    id: data.event_id, suggestionId: data.suggestion_id, state: "pending",
    reason: typeof data.reason === "string" ? data.reason : "",
    summary: typeof data.summary === "string" ? data.summary : "",
    tags: Array.isArray(data.tags) ? data.tags.filter((item): item is string => typeof item === "string") : [],
    operation: { tool_name: String(operation.tool_name ?? ""), tool_call_id: String(operation.tool_call_id ?? "") },
    rawRecordRefs: Array.isArray(data.raw_record_refs) ? data.raw_record_refs.filter((item): item is string => typeof item === "string") : [],
  }] };
  return appendActivity(
    next,
    activityEntry(
      event,
      {
        kind: "memory",
        actorKind: "main_assistant",
        actorId: "main",
        title: "发现可保存的记忆依据",
        detail: typeof data.reason === "string" ? data.reason : "等待决定是否保存",
      },
      data.event_id,
    ),
  );
}

function applyMemoryDecision(state: StreamState, event: SSEEvent): StreamState {
  const data = event.data;
  if (typeof data.suggestion_id !== "string") return state;
  const decision = data.state === "accepted" ? "accepted" : data.state === "ignored" ? "ignored" : null;
  if (!decision) return state;
  const next: StreamState = { ...state, declarations: state.declarations.map((item) =>
    item.suggestionId === data.suggestion_id ? { ...item, state: decision } : item,
  ) };
  return appendActivity(
    next,
    activityEntry(
      event,
      {
        kind: "memory",
        actorKind: "main_assistant",
        actorId: "main",
        title: decision === "accepted" ? "记忆建议已接受" : "记忆建议已忽略",
        detail: typeof data.reason === "string" ? data.reason : `建议 ${data.suggestion_id}`,
      },
      data.suggestion_id,
    ),
  );
}

const TEAMMATE_STATUS_TEXT: Record<string, string> = {
  created: "已创建",
  executing: "执行中",
  waiting: "等待中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

const TASK_STATUS_TEXT: Record<string, string> = {
  pending: "待执行",
  ready: "待开始",
  blocked: "受阻",
  executing: "执行中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

function teamTaskDetail(title: string, status: string, version: number, assignee: string): string {
  const details = [TASK_STATUS_TEXT[status] ?? status];
  if (version > 0) details.push(`第 ${version} 版`);
  if (assignee) details.push(`负责 ${assignee}`);
  return `${displayTitle(title)}：${details.join("，")}`;
}

function teamBoardActivity(state: StreamState, event: SSEEvent): StreamState {
  const message = asRecord(event.data.message);
  if (message) {
    const sender = asText(message.sender_actor_id) || "unknown";
    const recipient = asText(message.recipient_actor_id) || "unknown";
    const content = asText(message.content);
    return appendActivity(
      state,
      activityEntry(event, {
        kind: "teammate",
        actorKind: sender.startsWith("teammate:") ? "teammate" : "main_assistant",
        actorId: sender,
        title: "团队定向消息",
        detail: `${actorLabel(sender)} 发给 ${actorLabel(recipient)}：${content}`,
      }),
    );
  }
  const task = asRecord(event.data.task);
  if (task) {
    const creator = asText(task.creator_actor_id) || "main";
    const title = asText(task.title) || "未命名任务";
    const status = asText(task.status) || "unknown";
    const version = typeof task.version === "number" ? task.version : 1;
    const assignee = asText(task.assignee_actor_id);
    return appendActivity(
      state,
      activityEntry(event, {
        kind: "team",
        actorKind: creator.startsWith("teammate:") ? "teammate" : "main_assistant",
        actorId: creator,
        title: "团队任务更新",
        detail: teamTaskDetail(title, status, version, assignee),
      }),
    );
  }
  return appendActivity(
    state,
    activityEntry(event, {
      kind: "team",
      actorKind: "system",
      actorId: "team",
      title: "团队看板已更新",
      detail: `序列 ${String(event.data.sequence ?? "")}`.trim(),
    }),
  );
}

function applyInterfaceGenerated(state: StreamState, data: InterfaceGeneratedData): StreamState {
  if (!data || typeof data.interface_id !== "string" || !data.interface_id) return state;
  const descriptor = data.descriptor;
  if (!descriptor || typeof descriptor !== "object" || typeof descriptor.program !== "string") {
    return state;
  }
  const decision =
    data.decision === "downgrade" || data.decision === "deny" ? data.decision : "allow";
  const record: GeneratedInterfaceRecord = {
    interfaceId: data.interface_id,
    toolCallId: typeof data.tool_call_id === "string" ? data.tool_call_id : "",
    descriptor,
    decision,
    reason: typeof data.reason === "string" ? data.reason : "",
    rule: typeof data.rule === "string" ? data.rule : undefined,
    code: typeof data.code === "string" ? data.code : null,
  };
  const index = state.interfaces.findIndex((item) => item.interfaceId === record.interfaceId);
  const interfaces =
    index === -1
      ? [...state.interfaces, record]
      : state.interfaces.map((item, i) => (i === index ? record : item));
  return { ...state, interfaces };
}

function endTeammateReply(state: StreamState, actorId: string, runId: string | null): StreamState {
  const active = state.collaboration.teammateRunIds[actorId];
  if (active && runId && runId !== active) return state;
  const teammateStreaming = { ...state.collaboration.teammateStreaming };
  const teammateRunIds = { ...state.collaboration.teammateRunIds };
  delete teammateStreaming[actorId];
  delete teammateRunIds[actorId];
  return { ...state, collaboration: { ...state.collaboration, teammateStreaming, teammateRunIds } };
}

function applyStreamEventInner(state: StreamState, event: SSEEvent, coveredByHistory: boolean): StreamState {
  // Replayed frames may still supply activities and tool outcomes that have
  // no representation in message history. Preserve the newer session snapshot.
  if (coveredByHistory) {
    if (event.type === "interrupt.requested" || event.type === "interrupt.resolved") return state;
    if (["session.status", "run.completed", "error", "message.delta", "message.completed"].includes(event.type)) {
      const runId = asText(event.data.run_id);
      const actor = actorFor(event.data, state.collaboration, runId);
      if (actor.actorKind === "main_assistant") return state;
      if (event.type === "message.delta" && state.collaboration.teammateRunIds[actor.actorId] !== runId) return state;
    }
  }
  switch (event.type) {
    case "message.delta": {
      const delta = typeof event.data.delta === "string" ? event.data.delta : "";
      const runId = asText(event.data.run_id) || null;
      const actor = actorFor(event.data, state.collaboration, runId);
      if (actor.actorKind === "teammate") {
        if (!delta) return state;
        const { teammateRunIds, teammateStreaming } = state.collaboration;
        const previous = teammateRunIds[actor.actorId];
        const prefix = previous && runId && runId !== previous ? "" : teammateStreaming[actor.actorId] ?? "";
        return {
          ...state,
          collaboration: {
            ...state.collaboration,
            teammateStreaming: { ...teammateStreaming, [actor.actorId]: prefix + delta },
            teammateRunIds: runId ? { ...teammateRunIds, [actor.actorId]: runId } : teammateRunIds,
          },
        };
      }
      return {
        ...state,
        streamingText: (state.streamingText ?? "") + delta,
        error: null,
        collaboration: {
          ...state.collaboration,
          streamingRunId: runId ?? state.collaboration.streamingRunId,
        },
      };
    }
    case "message.completed": {
      const runId = asText(event.data.run_id) || null;
      const actor = actorFor(event.data, state.collaboration, runId);
      const blocks = Array.isArray(event.data.content)
        ? (event.data.content as ContentBlock[])
        : [];
      const status = event.data.status === "cancelled" ? "cancelled" : "completed";
      const text = blocks.map((block) => block?.text ?? "").join("");
      if (actor.actorKind === "teammate") {
        return appendActivity(
          endTeammateReply(state, actor.actorId, runId),
          activityEntry(event, {
            kind: "teammate",
            actorKind: "teammate",
            actorId: actor.actorId,
            title: status === "cancelled" ? "协作者回复已取消" : "协作者回复",
            detail: text || "（无文本内容）",
          }),
        );
      }
      if (state.messages.some((item) => item.event_id === event.id)) {
        return {
          ...state,
          streamingText: null,
          error: null,
          collaboration: { ...state.collaboration, streamingRunId: null },
        };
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
      let next: StreamState = {
        ...state,
        messages: [...state.messages, message],
        streamingText: null,
        error: null,
        collaboration: { ...state.collaboration, streamingRunId: null },
      };
      if (status === "cancelled") {
        next = appendActivity(
          next,
          activityEntry(event, {
            kind: "cancel",
            actorKind: "system",
            actorId: "system",
            title: "回复已停止",
            detail: "保留已输出的部分内容",
          }),
        );
      }
      return next;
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
      const ids = Array.isArray(event.data.operation_ids)
        ? event.data.operation_ids.filter((item): item is string => typeof item === "string")
        : [];
      const runId = asText(event.data.run_id) || null;
      const actor = actorFor(event.data, state.collaboration, runId);
      const next: StreamState = coveredByHistory || actor.actorKind === "teammate"
        ? state
        : { ...state, runState: "waiting", waitingOperationIds: ids };
      return appendActivity(
        next,
        activityEntry(event, {
          kind: "waiting",
          actorKind: actor.actorKind,
          actorId: actor.actorId,
          title: "等待后台操作",
          detail: ids.length > 0
            ? `等待操作：${ids.map((id) => `#${id}`).join("、")}`
            : "等待后台操作完成",
        }),
      );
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
      const waitingOperationIds = coveredByHistory
        ? state.waitingOperationIds : state.waitingOperationIds.filter((id) => id !== operationId);
      const runState = coveredByHistory || state.runState === "interrupted" ||
        actorFor(data, state.collaboration, asText(data.run_id)).actorKind === "teammate"
        ? state.runState
        : waitingOperationIds.length > 0
          ? "waiting"
          : "running";
      let updated: StreamState = {
        ...state, reviews: upsertReview(state.reviews, next), waitingOperationIds,
        processedOperationIds: [...(state.processedOperationIds ?? []), operationId],
        runState,
      };
      if (failed) {
        const errorRecord = asRecord(data.error);
        const message = asText(errorRecord?.message) || "后台操作失败，未产生结果";
        updated = appendActivity(
          updated,
          activityEntry(event, {
            kind: "failure",
            actorKind: "main_assistant",
            actorId: "main",
            title: "后台操作失败",
            detail: message,
          }),
        );
      } else {
        updated = appendActivity(
          updated,
          activityEntry(event, {
            kind: "tool",
            actorKind: "main_assistant",
            actorId: "main",
            title: "后台操作完成",
            detail: `操作 ${operationId} 已完成`,
          }),
        );
      }
      return updated;
    }
    case "session.status": {
      const runId = asText(event.data.run_id) || null;
      let next = state;
      if (runId && hasExplicitActor(event.data)) {
        next = withRunActor(
          next,
          runId,
          actorFor(event.data, next.collaboration, runId),
          true,
        );
      }
      const actor = actorFor(event.data, next.collaboration, runId);
      if (actor.actorKind === "teammate") {
        const status = asText(event.data.status) || "unknown";
        return appendActivity(
          next,
          activityEntry(event, {
            kind: "teammate",
            actorKind: "teammate",
            actorId: actor.actorId,
            title: "协作者状态更新",
            detail: TEAMMATE_STATUS_TEXT[status] ?? status,
          }),
        );
      }
      const applied = applySessionStatus(next, event.data);
      if (event.data.status === "cancelled") {
        return appendActivity(
          applied,
          activityEntry(event, {
            kind: "cancel",
            actorKind: "system",
            actorId: "system",
            title: "运行已取消",
            detail: "当前运行已停止",
          }),
        );
      }
      return applied;
    }
    case "run.completed": {
      const runId = asText(event.data.run_id) || null;
      const actor = actorFor(event.data, state.collaboration, runId);
      const explicit = hasExplicitActor(event.data);
      let next = withRunActor(state, runId, actor, explicit);
      const status = asText(event.data.status);
      if (actor.actorKind === "teammate") {
        next = endTeammateReply(next, actor.actorId, runId);
        const errorRecord = asRecord(event.data.error);
        if (status === "failed" || status === "error" || errorRecord) {
          return appendActivity(
            next,
            activityEntry(event, {
              kind: "failure",
              actorKind: "teammate",
              actorId: actor.actorId,
              title: "协作者运行失败",
              detail: limitMessage(errorRecord?.code) ??
                (asText(errorRecord?.message) || asText(event.data.summary) || "协作者运行未完成"),
            }),
          );
        }
        if (status === "cancelled") {
          return appendActivity(
            next,
            activityEntry(event, {
              kind: "cancel",
              actorKind: "teammate",
              actorId: actor.actorId,
              title: "协作者运行已取消",
              detail: asText(event.data.summary) || "协作者已停止",
            }),
          );
        }
        const summary = asText(event.data.summary);
        return appendActivity(
          next,
          activityEntry(event, {
            kind: "teammate",
            actorKind: "teammate",
            actorId: actor.actorId,
            title: "协作者运行完成",
            detail: summary || `${actor.actorId} 已完成本轮工作`,
          }),
        );
      }
      const runState = status === "interrupted" || next.runState === "interrupted"
        ? "interrupted"
        : status === "waiting"
          ? "waiting"
          : status === "cancelled"
            ? "cancelled"
            : "idle";
      next = { ...next, runState };
      const errorRecord = asRecord(event.data.error);
      if (status === "failed" || status === "error" || errorRecord) {
        return appendActivity(
          next,
          activityEntry(event, {
            kind: "failure",
            actorKind: "main_assistant",
            actorId: actor.actorId,
            title: "运行失败",
            detail: limitMessage(errorRecord?.code) ??
              (asText(errorRecord?.message) || asText(event.data.summary) || "运行未完成"),
          }),
        );
      }
      if (status === "cancelled") {
        return appendActivity(
          next,
          activityEntry(event, {
            kind: "cancel",
            actorKind: "system",
            actorId: "system",
            title: "运行已取消",
            detail: asText(event.data.summary) || "当前运行已停止",
          }),
        );
      }
      if (status === "waiting") {
        return appendActivity(
          next,
          activityEntry(event, {
            kind: "waiting",
            actorKind: "main_assistant",
            actorId: actor.actorId,
            title: "等待后台操作",
            detail: "运行进入等待状态",
          }),
        );
      }
      return next;
    }
    case "review.decided":
      return applyReviewDecided(state, event.data as unknown as ReviewDecisionData);
    case "tool_call.started":
      return applyToolCallStarted(state, event.data as unknown as ToolCallStartedData);
    case "tool_call.completed":
      return applyToolCallCompleted(state, event.data as unknown as ToolCallCompletedData);
    case "interrupt.requested": {
      const data = event.data as unknown as InterruptRequestedData;
      const applied = applyInterruptRequested(state, data);
      const actorKind = data.actor_kind ?? "main_assistant";
      const actorId = data.actor_id ?? "main";
      const tools = (data.reviews ?? []).map((review) => review.tool_name).filter(Boolean);
      return appendActivity(
        applied,
        activityEntry(event, {
          kind: "waiting",
          actorKind,
          actorId,
          title: "等待人工确认",
          detail: `${actorKind === "teammate" ? `协作者 ${actorId}` : "主助手"}请求确认${tools.length > 0 ? `：${tools.join("、")}` : ""}`,
        }),
      );
    }
    case "interrupt.resolved": {
      const data = event.data as unknown as InterruptResolvedData;
      const applied = applyInterruptResolved(state, data);
      return appendActivity(
        applied,
        activityEntry(event, {
          kind: "review",
          actorKind: "user",
          actorId: "user",
          title: "人工确认已处理",
          detail: `处理方式：${data.action === "confirm" ? "确认执行" : data.action === "reject" ? "拒绝执行" : data.action === "edit" ? "修改参数" : data.action}`,
        }),
      );
    }
    case "memory.card.written":
      return applyMemoryCardWritten(state, event);
    case "memory.card.tombstoned":
      return applyMemoryCardTombstoned(state, event);
    case "memory.card.suggested":
      return applyMemorySuggestion(state, event);
    case "memory.card.decided":
      return applyMemoryDecision(state, event);
    case "artifact.created":
      return applyArtifactCreated(state, event);
    case "skill.activated":
    case "skill.deactivated":
      return applySkillEvent(state, event.type, event.data);
    case "goal.changed": {
      const { message_id, content, seq } = event.data;
      if (typeof message_id !== "string" || typeof seq !== "number" || !Array.isArray(content) ||
          state.messages.some((item) => item.event_id === event.id || item.id === message_id)) return state;
      const message: Message = {
        id: message_id, session_id: event.session_id, seq, role: "assistant",
        content, artifact_refs: [], skill_activations: [], status: "completed",
        event_id: event.id, created_at: event.created_at,
      };
      return { ...state, messages: [...state.messages, message].sort((a, b) => a.seq - b.seq) };
    }
    case "team.board.updated":
      return teamBoardActivity(state, event);
    case "interface.generated":
      return applyInterfaceGenerated(state, event.data as unknown as InterfaceGeneratedData);
    case "context.usage.updated": {
      // 上下文面板展示主助手的上下文用量；协作者各自的用量不覆盖它。
      if (asText(event.data.actor_kind) === "teammate") return state;
      const usage = contextUsageFromEvent(event.data);
      return usage === null ? state : { ...state, contextUsage: usage };
    }
    case "error": {
      const message = limitMessage(event.data.code) ?? (asText(event.data.message) || "回复生成失败，请重试");
      const runId = asText(event.data.run_id) || null;
      const actor = actorFor(event.data, state.collaboration, runId);
      if (actor.actorKind === "teammate") {
        return appendActivity(
          endTeammateReply(state, actor.actorId, runId),
          activityEntry(event, {
            kind: "failure",
            actorKind: "teammate",
            actorId: actor.actorId,
            title: "协作者运行失败",
            detail: message,
          }),
        );
      }
      return appendActivity(
        {
          ...state,
          streamingText: null,
          error: message,
          runState: "idle",
          collaboration: { ...state.collaboration, streamingRunId: null },
        },
        activityEntry(event, {
          kind: "failure",
          actorKind: "main_assistant",
          actorId: actor.actorId,
          title: "回复生成失败",
          detail: message,
        }),
      );
    }
    default:
      return state;
  }
}

export function applyStreamEvent(state: StreamState, event: SSEEvent, coveredByHistory = false): StreamState {
  const cursor = cursorOf(event);
  const parsed = parseCursor(cursor);
  const lastParsed = parseCursor(state.collaboration.lastEventCursor);
  if (parsed && lastParsed) {
    const order = compareCursor(parsed, lastParsed);
    if (order < 0) return state;
    if (order === 0 && state.collaboration.lastEventType === event.type) return state;
  }
  const next = applyStreamEventInner(state, event, coveredByHistory);
  if (next.runState !== "interrupted" && next.pendingInterrupts.some((item) => item.actorKind === "main_assistant")) {
    return withCursor({ ...next, runState: "interrupted" }, event, cursor);
  }
  return withCursor(next, event, cursor);
}

export function seedTeamBoardActivities(state: StreamState, board: TeamBoard): StreamState {
  let next = state;
  for (const task of board.tasks) {
    const creator = task.creator_actor_id || "main";
    next = appendActivity(next, {
      id: `loaded:task:${task.id}:v${task.version}`,
      kind: "team",
      actorKind: creator.startsWith("teammate:") ? "teammate" : "main_assistant",
      actorId: creator,
      title: "团队任务更新",
      detail: teamTaskDetail(task.title, task.status, task.version, task.assignee_actor_id),
      raw: { task } as Record<string, unknown>,
      createdAt: task.updated_at,
    });
  }
  for (const message of board.messages) {
    const sender = message.sender_actor_id || "unknown";
    next = appendActivity(next, {
      id: `loaded:message:${message.id}`,
      kind: "teammate",
      actorKind: sender.startsWith("teammate:") ? "teammate" : "main_assistant",
      actorId: sender,
      title: "团队定向消息",
      detail: `${actorLabel(sender)} 发给 ${actorLabel(message.recipient_actor_id || "unknown")}：${message.content}`,
      raw: { message } as Record<string, unknown>,
      createdAt: message.created_at,
    });
  }
  return next;
}

export function recordLocalActivity(
  state: StreamState,
  activity: Omit<ActivityEntry, "id" | "createdAt">,
): StreamState {
  const id = typeof crypto !== "undefined" && "randomUUID" in crypto
    ? `local:${crypto.randomUUID()}`
    : `local:${Date.now()}:${Math.random().toString(16).slice(2)}`;
  return appendActivity(state, {
    ...activity,
    id,
    createdAt: new Date().toISOString(),
  });
}

export function syncSessionState(
  state: StreamState,
  session: Session,
  pending: PendingConfirmation[] | null,
): StreamState {
  const next = {
    ...state,
    runState: session.run_state ?? state.runState,
    waitingOperationIds: (session.waiting_for ?? []).flatMap((item) =>
      typeof item.operation_id === "string" ? [item.operation_id] : [],
    ),
  };
  return pending === null ? next : mergePendingConfirmations(next, pending);
}

export function mergePendingConfirmations(
  state: StreamState,
  confirmations: PendingConfirmation[],
): StreamState {
  const pendingInterrupts = confirmations.map((confirmation) => {
    const existing = state.pendingInterrupts.find(
      (item) => item.interruptId === confirmation.interrupt_id,
    );
    if (existing && (existing.version ?? 1) > confirmation.version) return existing;
    return {
      interruptId: confirmation.interrupt_id,
      runId: confirmation.run_id,
      reviews: confirmation.reviews ?? [],
      actorKind: confirmation.actor_kind,
      actorId: confirmation.actor_id,
      version: confirmation.version,
    };
  });
  // An empty projection is not evidence that an interrupted main run has resumed.
  return withPendingInterrupts(state, pendingInterrupts);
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
