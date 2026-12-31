import type { components } from "./generated";

export * from "./generated";

export type ApiSchemas = components["schemas"];
export type ApiErrorResponse = ApiSchemas["ErrorResponse"];
export type HotNote = ApiSchemas["HotNoteEnvelope"];
export type HotNoteRevision = ApiSchemas["HotNoteRevision"];
export type MemoryIndexRevision = ApiSchemas["MemoryIndexRevision"];
export type Goal = ApiSchemas["Goal"];
export type User = ApiSchemas["User"];
export type Teammate = ApiSchemas["Teammate"];
export type TeamBoard = ApiSchemas["TeamBoardEnvelope"];
export type TeamTask = ApiSchemas["TeamTask"];
export type TeamMessage = ApiSchemas["TeamMessage"];

export type RunState = "idle" | "running" | "interrupted" | "waiting" | "cancelled" | "archive_failed";

export interface Session {
  id: string;
  tenant_id: string;
  user_id: string;
  kind: "research_task" | "legacy_stage";
  stage: "molecule" | "formulation" | "material" | null;
  history_completeness?: "complete" | "not_declared";
  title: string | null;
  status: "initializing" | "initializing_failed" | "active" | "archived";
  review_mode?: "auto" | "manual";
  run_state?: RunState;
  active_run_id?: string | null;
  waiting_for?: Array<{ operation_id?: string }>;
  last_event_id?: string | null;
  depth: number;
  parent_session_id: string | null;
  handoff_id?: string | null;
  read_only?: boolean;
  created_at: string;
  updated_at: string;
  last_message_at: string | null;
}

export interface ContentBlock {
  type: "text";
  text: string;
}

export interface Message {
  id: string;
  session_id: string;
  seq: number;
  role: "user" | "assistant" | "tool" | "system";
  content: ContentBlock[];
  artifact_refs: string[];
  skill_activations: unknown[];
  status?: "completed" | "cancelled";
  event_id?: string | null;
  created_at: string;
}

export type ArtifactType =
  | "molecule_candidates"
  | "formulation_candidates"
  | "evidence_list"
  | "experiment_plan"
  | "experiment_planning_report";

export type ArtifactStatus = "pending_review" | "approved" | "rejected";
export type ArtifactValidationState = "verified" | "failed" | "indeterminate" | "unverified";
export type ArtifactAction = "confirm" | "edit" | "reject";
export type ExportFormat = "docx" | "pdf";

export interface ArtifactExport {
  artifact_id: string;
  format: ExportFormat;
  object_key: string;
  filename: string;
  content_type: string;
  size: number;
}

export interface ArtifactExportResult {
  artifact: Artifact;
  export: ArtifactExport;
}

export interface ArtifactDownload {
  blob: Blob;
  filename: string;
}

export interface Artifact {
  id: string;
  tenant_id: string;
  session_id: string;
  artifact_type: ArtifactType;
  title: string;
  summary: string;
  payload: Record<string, unknown>;
  object_key?: string | null;
  status: ArtifactStatus;
  created_at: string;
  updated_at?: string | null;
  refs?: string[];
  revision?: number;
  supersedes_artifact_id?: string | null;
  validation_state?: ArtifactValidationState;
  validation_report?: Record<string, unknown> | null;
  tool_call_id?: string | null;
}

export interface HandoffDraftContextReport {
  total_messages: number;
  included_messages: number;
  summarized_messages: number;
  dropped_messages: number;
  truncated_messages: number;
  max_tokens: number;
}

export interface HandoffDocument {
  id: string;
  handoff_id: string;
  tenant_id: string;
  from_session_id: string;
  to_session_id: string | null;
  from_stage: "molecule" | "formulation" | "material";
  to_stage: "molecule" | "formulation" | "material";
  instruction: string;
  prompt: string;
  payload: Record<string, unknown>;
  artifact_refs: string[];
  suggested_skills: string[];
  redaction_notes: string[];
  context_report?: Partial<HandoffDraftContextReport> | null;
  status: "draft" | "confirmed" | "failed";
  created_by: string | null;
  created_at: string;
  confirmed_at: string | null;
  idempotency_key: string | null;
  schema_version?: string;
}

export interface HandoffEdits {
  prompt?: string;
  payload?: Record<string, unknown>;
  artifact_refs?: string[];
  suggested_skills?: string[];
}

export interface HandoffList {
  handoffs: HandoffDocument[];
  incoming: HandoffDocument | null;
}

export interface HandoffContext {
  handoff: HandoffDocument | null;
  artifacts: Artifact[];
}

export interface LineageTreeNode extends Session {
  children: LineageTreeNode[];
}

export type SSEEventType =
  | "message.delta"
  | "message.completed"
  | "tool_call.started"
  | "tool_call.completed"
  | "review.decided"
  | "artifact.created"
  | "skill.activated"
  | "skill.deactivated"
  | "interrupt.requested"
  | "interrupt.resolved"
  | "session.status"
  | "error"
  | "run.completed"
  | "memory.hot_note.updated"
  | "memory.index.created"
  | "memory.index.revised"
  | "memory.index.suggested"
  | "memory.index.decided"
  | "mcp.declaration"
  | "operation.started"
  | "operation.waiting"
  | "operation.completed"
  | "goal.changed"
  | "team.board.updated"
  | "interface.generated";

export interface SSEEvent {
  schema_version: string;
  id: string;
  type: SSEEventType;
  session_id: string;
  data: Record<string, unknown>;
  created_at: string;
  cursor?: string;
}

export type InterfaceSurface =
  | "message"
  | "hot_note"
  | "memory_index"
  | "activity_timeline"
  | "team_board"
  | "review_detail"
  | "validation_detail";

export interface InterfaceDescriptor {
  schema_version: string;
  kind: string;
  library: string;
  library_version: string;
  program: string;
  surface?: InterfaceSurface;
  source_tool_call_ids?: string[];
}

export type PresentationDecision = "allow" | "downgrade" | "deny";

export interface PresentationRecord {
  decision: PresentationDecision;
  reason: string;
  rule: string;
  code?: string | null;
  rule_tier?: string;
  rules_version?: string;
  rules_source?: string;
  source_tool_call_ids?: string[];
  source?: string;
  classifier?: string | null;
}

export interface InterfaceGeneratedData {
  tenant_id: string;
  interface_id: string;
  tool_call_id: string;
  descriptor: InterfaceDescriptor;
  decision: PresentationDecision;
  reason: string;
  rule: string;
  code?: string | null;
  rule_tier?: string;
  rules_version?: string;
  rules_source?: string;
  source_tool_call_ids?: string[];
  source?: string;
  classifier?: string | null;
}

export type ReviewDecision = "allow" | "escalate" | "deny";
export type ReviewMode = "auto" | "manual";
export type InterruptAction = "confirm" | "edit" | "reject";

export interface ReviewDecisionData {
  tenant_id: string;
  tool_call_id: string;
  tool_name: string;
  mcp_server: string;
  input: Record<string, unknown>;
  decision: ReviewDecision;
  reason: string;
  rule: string;
  review_mode: ReviewMode;
}

export interface PendingReviewItem {
  tool_call_id: string;
  tool_name: string;
  mcp_server: string;
  input: Record<string, unknown>;
  reason: string;
}

export interface InterruptRequestedData {
  tenant_id: string;
  run_id: string;
  interrupt_id: string;
  reviews: PendingReviewItem[];
  actor_kind?: "main_assistant" | "teammate";
  actor_id?: string;
  user_id?: string | null;
  teammate_id?: string | null;
}

export interface InterruptResolvedData {
  tenant_id: string;
  interrupt_id: string;
  action: InterruptAction;
  decisions: ReviewDecisionData[];
}

export interface ToolCallStartedData {
  tenant_id: string;
  tool_call_id: string;
  tool_name: string;
  mcp_server: string;
  input: Record<string, unknown>;
  review_result: ReviewDecision;
}

export interface ToolCallCompletedData {
  tenant_id: string;
  tool_call_id: string;
  tool_name: string;
  status: "pending" | "success" | "error" | "timeout";
  output: unknown;
  error: Record<string, unknown> | null;
  duration_ms: number;
  review_result: ReviewDecision;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public retryAfter: number | null = null,
    public details: Record<string, unknown> | null = null,
  ) {
    super(message);
  }
}

function parseRetryAfter(value: string | null): number | null {
  if (!value) return null;
  const seconds = /^\d+$/.test(value)
    ? Number(value)
    : value.endsWith(" GMT") ? Math.ceil((Date.parse(value) - Date.now()) / 1000) : NaN;
  return Number.isSafeInteger(seconds) && seconds > 0 ? seconds : null;
}

async function responseError(response: Response): Promise<ApiError> {
  const payload: Partial<ApiErrorResponse> | null = await response.json().catch(() => null);
  const details =
    payload?.details && typeof payload.details === "object" && !Array.isArray(payload.details)
      ? payload.details
      : null;
  return new ApiError(
    response.status,
    typeof payload?.code === "string" ? payload.code : "INTERNAL",
    typeof payload?.message === "string" ? payload.message : response.statusText,
    parseRetryAfter(response.headers.get("Retry-After")),
    details,
  );
}

function readCookie(name: string): string | null {
  const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}

export class ApiClient {
  constructor(private baseUrl = "") {}

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const headers = new Headers(init.headers);
    if (init.body) headers.set("Content-Type", "application/json");
    const method = (init.method ?? "GET").toUpperCase();
    if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
      const csrf = readCookie("csrftoken");
      if (csrf) headers.set("X-CSRFToken", csrf);
    }
    const response = await fetch(`${this.baseUrl}${path}`, {
      ...init,
      headers,
      credentials: "include",
    });
    if (response.status === 204) return undefined as T;
    if (!response.ok) throw await responseError(response);
    return response.json().catch(() => ({})) as Promise<T>;
  }

  async me(): Promise<User | null> {
    const data = await this.request<{ user: User | null }>("/api/auth/me");
    return data.user;
  }

  async login(username: string, password: string): Promise<User> {
    const data = await this.request<{ user: User }>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
    return data.user;
  }

  async logout(): Promise<void> {
    await this.request<void>("/api/auth/logout", { method: "POST" });
  }

  async listSessions(): Promise<Session[]> {
    const data = await this.request<{ sessions: Session[] }>("/api/sessions");
    return data.sessions;
  }

  async createSession(input: { stage?: string; title?: string } = {}): Promise<Session> {
    const data = await this.request<{ session: Session }>("/api/sessions", {
      method: "POST",
      body: JSON.stringify(input),
    });
    return data.session;
  }

  async lineage(): Promise<LineageTreeNode[]> {
    const data = await this.request<{ roots: LineageTreeNode[] }>("/api/sessions/lineage");
    return data.roots;
  }

  async createHandoffDraft(sessionId: string, instruction: string): Promise<HandoffDocument> {
    const data = await this.request<{ handoff: HandoffDocument }>(
      `/api/sessions/${sessionId}/handoff/drafts`,
      { method: "POST", body: JSON.stringify({ instruction }) },
    );
    return data.handoff;
  }

  async confirmHandoff(
    sessionId: string,
    handoffId: string,
    edits: HandoffEdits,
    idempotencyKey: string,
  ): Promise<{ handoff: HandoffDocument; session: Session }> {
    return this.request(`/api/sessions/${sessionId}/handoffs/${handoffId}/confirm`, {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey },
      body: JSON.stringify(edits),
    });
  }

  async listHandoffs(sessionId: string): Promise<HandoffList> {
    return this.request(`/api/sessions/${sessionId}/handoffs`);
  }

  async getHandoffContext(sessionId: string): Promise<HandoffContext> {
    return this.request(`/api/sessions/${sessionId}/handoff-context`);
  }

  async retryHandoffInitialization(sessionId: string): Promise<Session> {
    const data = await this.request<{ session: Session }>(
      `/api/sessions/${sessionId}/handoff/retry`,
      { method: "POST" },
    );
    return data.session;
  }

  async listGoals(sessionId: string): Promise<Goal[]> {
    const data = await this.request<ApiSchemas["GoalsEnvelope"]>(`/api/sessions/${sessionId}/goals`);
    return data.goals;
  }

  async createGoal(sessionId: string, objective: string, requestId: string, budget?: number): Promise<Goal> {
    const data = await this.request<ApiSchemas["GoalEnvelope"]>(`/api/sessions/${sessionId}/goals`, {
      method: "POST", body: JSON.stringify({ objective, request_id: requestId, budget }),
    });
    return data.goal;
  }

  async raiseGoalBudget(sessionId: string, goalId: string, budget: number): Promise<Goal> {
    const data = await this.request<ApiSchemas["GoalEnvelope"]>(
      `/api/sessions/${sessionId}/goals/${goalId}/budget`,
      { method: "POST", body: JSON.stringify({ budget }) },
    );
    return data.goal;
  }

  async pauseGoal(sessionId: string, goalId: string): Promise<Goal> {
    const data = await this.request<ApiSchemas["GoalEnvelope"]>(
      `/api/sessions/${sessionId}/goals/${goalId}/pause`, { method: "POST" },
    );
    return data.goal;
  }

  async resumeGoal(sessionId: string, goalId: string, supplement?: string): Promise<Goal> {
    const data = await this.request<ApiSchemas["GoalEnvelope"]>(
      `/api/sessions/${sessionId}/goals/${goalId}/resume`,
      { method: "POST", body: JSON.stringify({ supplement }) },
    );
    return data.goal;
  }

  async cancelGoal(sessionId: string, goalId: string): Promise<Goal> {
    const data = await this.request<ApiSchemas["GoalEnvelope"]>(
      `/api/sessions/${sessionId}/goals/${goalId}/cancel`, { method: "POST" },
    );
    return data.goal;
  }

  async getSession(sessionId: string): Promise<Session> {
    const data = await this.request<{ session: Session }>(`/api/sessions/${sessionId}`);
    return data.session;
  }

  getRawArchive(sessionId: string) {
    return this.request<{ status: RawArchiveStatus; records: RawArchiveRecord[] }>(
      `/api/sessions/${sessionId}/raw-records`,
    );
  }

  async getRawArchiveStatus(sessionId: string): Promise<RawArchiveStatus> {
    return (await this.getRawArchive(sessionId)).status;
  }

  async listRawArchiveAnomalies(sessionId: string): Promise<RawArchiveAnomaly[]> {
    const data = await this.request<{ anomalies: RawArchiveAnomaly[] }>(
      `/api/sessions/${sessionId}/raw-records/reconciliation`,
    );
    return data.anomalies;
  }

  async listRawArchiveRecords(sessionId: string): Promise<RawArchiveRecord[]> {
    return (await this.getRawArchive(sessionId)).records;
  }

  async listPendingConfirmations(sessionId: string): Promise<PendingConfirmation[]> {
    const data = await this.request<{ confirmations: PendingConfirmation[] }>(
      `/api/sessions/${sessionId}/confirmations`,
    );
    return data.confirmations;
  }

  async listMemoryIndexes(sessionId: string): Promise<MemoryIndexRevision[]> {
    const data = await this.request<{ indexes: MemoryIndexRevision[] }>(`/api/sessions/${sessionId}/memory-indexes`);
    return data.indexes;
  }

  async getHotNote(sessionId: string): Promise<HotNote> {
    return this.request(`/api/sessions/${sessionId}/hot-note`);
  }

  async getHotNoteHistory(sessionId: string): Promise<ApiSchemas["HotNoteHistoryEnvelope"]> {
    return this.request(`/api/sessions/${sessionId}/hot-note/history`);
  }

  async listTeammates(sessionId: string): Promise<Teammate[]> {
    const data = await this.request<ApiSchemas["TeammatesEnvelope"]>(
      `/api/sessions/${sessionId}/teammates`,
    );
    return data.teammates;
  }

  async cancelTeammate(sessionId: string, teammateId: string): Promise<Teammate> {
    const data = await this.request<ApiSchemas["TeammateEnvelope"]>(
      `/api/sessions/${sessionId}/teammates/${teammateId}/cancel`,
      { method: "POST" },
    );
    return data.teammate;
  }

  async getTeamBoard(sessionId: string): Promise<TeamBoard> {
    return this.request(`/api/sessions/${sessionId}/team-board`);
  }

  async requestTeamAdjustment(
    sessionId: string,
    content: string,
    taskId?: string | null,
    expectedTaskVersion?: number | null,
  ): Promise<void> {
    await this.request(`/api/sessions/${sessionId}/team-adjustments`, {
      method: "POST",
      body: JSON.stringify({
        content,
        task_id: taskId ?? null,
        expected_task_version: expectedTaskVersion ?? null,
        idempotency_key: crypto.randomUUID(),
      }),
    });
  }

  async listMessages(sessionId: string): Promise<Message[]> {
    const data = await this.request<{ messages: Message[] }>(
      `/api/sessions/${sessionId}/messages`,
    );
    return data.messages;
  }

  async listArtifacts(sessionId: string): Promise<Artifact[]> {
    const data = await this.request<{ artifacts: Artifact[] }>(
      `/api/sessions/${sessionId}/artifacts`,
    );
    return data.artifacts;
  }

  async decideArtifact(
    sessionId: string,
    artifactId: string,
    action: ArtifactAction,
    payload?: Record<string, unknown>,
  ): Promise<Artifact> {
    const body: Record<string, unknown> = { action };
    if (payload !== undefined) body.payload = payload;
    const data = await this.request<{ artifact: Artifact }>(
      `/api/sessions/${sessionId}/artifacts/${artifactId}`,
      { method: "PATCH", body: JSON.stringify(body) },
    );
    return data.artifact;
  }

  async exportArtifact(
    sessionId: string,
    artifactId: string,
    format: ExportFormat,
  ): Promise<ArtifactExportResult> {
    return this.request(`/api/sessions/${sessionId}/artifacts/${artifactId}/export`, {
      method: "POST",
      body: JSON.stringify({ format }),
    });
  }

  async downloadArtifact(
    sessionId: string,
    artifactId: string,
    format: ExportFormat,
  ): Promise<ArtifactDownload> {
    const response = await fetch(
      `${this.baseUrl}/api/sessions/${sessionId}/artifacts/${artifactId}/export/${format}`,
      { credentials: "include" },
    );
    if (!response.ok) throw await responseError(response);
    const disposition = response.headers.get("Content-Disposition") ?? "";
    const match = disposition.match(/filename="?([^";]+)"?/);
    const filename = match ? match[1] : `experiment-plan-${artifactId}.${format}`;
    return { blob: await response.blob(), filename };
  }

  async sendMessage(sessionId: string, content: string, idempotencyKey = `message-${crypto.randomUUID()}`): Promise<{ message: Message; goal_reply?: Message; run_id: string }> {
    return this.request(`/api/sessions/${sessionId}/messages`, {
      method: "POST", headers: { "Idempotency-Key": idempotencyKey },
      body: JSON.stringify({ content }),
    });
  }

  async stopRun(sessionId: string): Promise<{ cancelled: boolean }> {
    return this.request(`/api/sessions/${sessionId}/stop`, { method: "POST" });
  }

  async setReviewMode(sessionId: string, mode: ReviewMode): Promise<Session> {
    const data = await this.request<{ session: Session }>(
      `/api/sessions/${sessionId}/review-mode`,
      {
        method: "PATCH",
        body: JSON.stringify({ mode }),
      },
    );
    return data.session;
  }

  async resumeInterrupt(
    sessionId: string,
    interruptId: string,
    input: {
      action: InterruptAction;
      args?: Record<string, unknown>;
      edits?: Record<string, Record<string, unknown>>;
      expectedVersion?: number;
    },
    idempotencyKey: string,
  ): Promise<{ run_id: string }> {
    const { expectedVersion, ...decision } = input;
    return this.request(`/api/sessions/${sessionId}/interrupts/${interruptId}/resume`, {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey },
      body: JSON.stringify({ ...decision, expected_version: expectedVersion }),
    });
  }

  openEventStream(
    sessionId: string,
    onEvent: (event: SSEEvent) => void,
    after?: string | null,
  ): EventSource {
    const query = after ? `?after=${encodeURIComponent(after)}` : "";
    const source = new EventSource(`${this.baseUrl}/api/sessions/${sessionId}/events${query}`, {
      withCredentials: true,
    });
    source.onmessage = (raw) => {
      try {
        const event = JSON.parse(raw.data) as SSEEvent;
        if (raw.lastEventId) event.cursor = raw.lastEventId;
        onEvent(event);
      } catch {
        // ignore malformed frames
      }
    };
    return source;
  }
}


export interface RawArchiveStatus {
  record_count: number;
  archive: "complete" | "incomplete" | "not_declared";
  prompt_trimmed: boolean;
  raw_missing: boolean;
  last_sequence: number | null;
  anomaly_count: number;
  pending_count?: number;
  limited_count?: number;
  object_incomplete?: boolean;
  historical_limited?: boolean;
}

export interface PendingConfirmation {
  confirmation_id: string;
  interrupt_id: string;
  run_id: string;
  actor_kind: "main_assistant" | "teammate";
  actor_id: string;
  version: number;
  reviews: PendingReviewItem[];
}

export interface RawArchiveRecord {
  id: string;
  tenant_id: string;
  session_id: string;
  user_id: string;
  run_id: string;
  sequence: number;
  actor_kind: string;
  actor_id: string;
  role: string;
  kind: string;
  payload: Record<string, unknown>;
  payload_text: string;
  sha256: string;
  source: string;
  integrity: string;
  integrity_verified: boolean;
  history_completeness: "complete" | "limited";
  correlation_id: string | null;
  causation_id: string | null;
  references: string[];
  created_at: string;
}

export interface RawArchiveAnomaly {
  kind: string;
  object_key: string | null;
  record_id: string | null;
  detail: string;
}
