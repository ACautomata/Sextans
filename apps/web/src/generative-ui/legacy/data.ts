// Data-reference bridge for free views: parses `kind:record-id` references,
// resolves them against the current research task's authoritative state
// (query records, artifacts, the task hot note and team board) and never
// leaves the current tenant/task scope. The injected payload is:
//   { refs: string[], records: [{ ref, kind, id, data }] }
// matching the backend extractor in
// services/agent-runtime/runtime/app/presentation/data_refs.py.

export type FreeViewDataRef = string | string[];

export interface FreeViewDataResolution {
  ok: boolean;
  data: unknown;
}

export type FreeViewDataResolver = (refs: string[]) => FreeViewDataResolution;

export const FREE_VIEW_DATA_REF_MAX = 8;
export const FREE_VIEW_DATA_REF_MAX_CHARS = 256;
export const FREE_VIEW_DATA_REF_MAX_ID_CHARS = 200;

export const FREE_VIEW_DATA_REF_KINDS = [
  "query_record",
  "artifact",
  "hot_note",
  "team_board",
  "memory_index",
  "activity_timeline",
  "review_record",
  "validation_report",
] as const;
export type FreeViewDataRefKind = (typeof FREE_VIEW_DATA_REF_KINDS)[number];

export interface FreeViewParsedDataRef {
  ref: string;
  kind: FreeViewDataRefKind;
  recordId: string;
}

export interface FreeViewResolvedRecord {
  ref: string;
  kind: FreeViewDataRefKind;
  id: string;
  data: unknown;
}

export interface FreeViewInjectedData {
  refs: string[];
  records: FreeViewResolvedRecord[];
}

const RECORD_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]*$/;

/** Normalizes a dataRef prop to a non-empty list of reference ids, or null. */
export function normalizeDataRef(value: unknown): string[] | null {
  const raw = Array.isArray(value) ? value : [value];
  if (raw.length === 0 || raw.length > FREE_VIEW_DATA_REF_MAX) return null;
  const refs: string[] = [];
  for (const item of raw) {
    if (typeof item !== "string") return null;
    const trimmed = item.trim();
    if (!trimmed || trimmed.length > FREE_VIEW_DATA_REF_MAX_CHARS) return null;
    if (hasControlCharacter(trimmed)) return null;
    if (!refs.includes(trimmed)) refs.push(trimmed);
  }
  return refs.length > 0 ? refs : null;
}

/** Parses one `kind:record-id` reference; malformed references return null. */
export function parseDataRef(value: string): FreeViewParsedDataRef | null {
  if (typeof value !== "string") return null;
  const ref = value.trim();
  if (!ref || ref.length > FREE_VIEW_DATA_REF_MAX_CHARS || hasControlCharacter(ref)) {
    return null;
  }
  const separator = ref.indexOf(":");
  if (separator <= 0) return null;
  const kind = ref.slice(0, separator);
  const recordId = ref.slice(separator + 1);
  if (!(FREE_VIEW_DATA_REF_KINDS as readonly string[]).includes(kind)) return null;
  if (!recordId || recordId.length > FREE_VIEW_DATA_REF_MAX_ID_CHARS) return null;
  if (!RECORD_ID_PATTERN.test(recordId)) return null;
  return { ref, kind: kind as FreeViewDataRefKind, recordId };
}

function hasControlCharacter(value: string): boolean {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code <= 0x1f || code === 0x7f) return true;
  }
  return false;
}

/** Fail-closed default so an unmounted host bridge never renders data as null. */
export function unavailableFreeViewDataResolver(): FreeViewDataResolution {
  return { ok: false, data: null };
}

export interface FreeViewQueryRecordSource {
  toolCallId: string;
  toolName: string;
  mcpServer: string;
  status: string;
  output?: unknown;
  input?: Record<string, unknown>;
  decision?: string;
  reason?: string;
  rule?: string;
  reviewMode?: string;
  error?: unknown;
  durationMs?: number;
}

export interface FreeViewMemoryIndexSource {
  index_id: string;
  tenant_id?: string;
  session_id?: string;
  version?: number;
  reason?: string;
  summary?: string;
  tags?: readonly string[];
  record_refs?: readonly {
    record_id?: string;
    kind?: string;
    sequence?: number;
    sha256?: string;
    role?: string;
  }[];
  content_sha256?: string;
  user_id?: string;
  idempotency_key?: string;
  actor_kind?: string;
  actor_id?: string;
  created_at?: string;
}

export interface FreeViewActivitySource {
  id: string;
  kind: string;
  actorKind?: string;
  actorId?: string;
  title?: string;
  detail?: string;
  createdAt?: string;
  raw?: unknown;
}

export interface FreeViewArtifactSource {
  id: string;
  object_key?: string | null;
  created_at?: string;
  updated_at?: string | null;
  supersedes_artifact_id?: string | null;
  tenant_id: string;
  session_id: string;
  artifact_type: string;
  title: string;
  summary: string;
  payload: Record<string, unknown>;
  status: string;
  revision?: number;
  refs?: string[];
  validation_state?: string;
  validation_report?: Record<string, unknown> | null;
}

export interface FreeViewHotNoteSource {
  session_id: string;
  version?: number;
  ok?: boolean;
  schema_version?: string;
  note?: {
    revision_id?: string;
    tenant_id?: string;
    session_id?: string;
    version?: number;
    content?: unknown;
    content_sha256?: string;
    created_at?: string;
  } | null;
}

export interface FreeViewTeamBoardSource {
  tasks: readonly unknown[];
  messages: readonly unknown[];
}

export interface FreeViewArchiveRecordSource {
  kind: string;
  payload: unknown;
  session_id?: string;
  sequence?: number;
}

/** Everything the host may expose to free views for the current task. */
export interface FreeViewTaskDataSources {
  sessionId: string | null;
  tenantId: string | null;
  reviews: readonly FreeViewQueryRecordSource[];
  artifacts: readonly FreeViewArtifactSource[];
  hotNote: FreeViewHotNoteSource | null;
  teamBoard: FreeViewTeamBoardSource | null;
  rawArchiveRecords: readonly FreeViewArchiveRecordSource[] | null;
  /** Current task's semantic memory indexes (REST projection plus live events). */
  memoryIndexes?: readonly FreeViewMemoryIndexSource[];
  /** Current task's timeline entries derived from the session event stream. */
  activities?: readonly FreeViewActivitySource[];
}

const SENSITIVE_KEY_NAMES = new Set([
  "authorization",
  "cookie",
  "set_cookie",
  "token",
  "secret",
  "credential",
  "credentials",
  "password",
  "passwd",
  "api_key",
  "apikey",
  "private_key",
]);

function isSensitiveKey(key: string): boolean {
  const normalized = key.toLowerCase().replace(/-/g, "_");
  if (SENSITIVE_KEY_NAMES.has(normalized)) return true;
  return (
    normalized.endsWith("_secret") ||
    normalized.endsWith("_password") ||
    normalized.endsWith("_token") ||
    normalized.endsWith("_api_key") ||
    normalized.endsWith("_credential") ||
    normalized.endsWith("_credentials")
  );
}

/** Recursively strips credential-shaped keys before data leaves the host. */
export function sanitizeFreeViewData(value: unknown): unknown {
  const seen = new WeakSet<object>();
  function scrub(item: unknown): unknown {
    if (item === null || typeof item !== "object") return item;
    if (seen.has(item)) return null;
    seen.add(item);
    if (Array.isArray(item)) return item.map(scrub);
    const result: Record<string, unknown> = {};
    for (const [key, entry] of Object.entries(item as Record<string, unknown>)) {
      if (isSensitiveKey(key)) continue;
      result[key] = scrub(entry);
    }
    return result;
  }
  return scrub(value);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * Archived tool results keep the MCP transport envelope (data + declarations)
 * while live tool_call.completed events carry the unwrapped business payload.
 * Unwrap so a replayed free view reads the same output shape as the live one.
 */
function queryRecordOutput(output: unknown): unknown {
  if (
    isRecord(output) &&
    output.schema_version === "mcp.tool-result.v1" &&
    "data" in output
  ) {
    return output.data;
  }
  return output;
}

/**
 * Builds the host resolver that reads only the current tenant/task's
 * authoritative records from existing workbench state. Any missing, malformed,
 * cross-task or unauthorized reference fails the whole resolution.
 */
export function createFreeViewDataResolver(
  sources: FreeViewTaskDataSources,
): FreeViewDataResolver {
  const sessionId = sources.sessionId;
  const tenantId = sources.tenantId;

  function queryRecord(recordId: string): unknown | null {
    const review = sources.reviews.find(
      (item) =>
        item.toolCallId === recordId &&
        item.status === "success" &&
        item.output !== undefined &&
        item.output !== null,
    );
    if (review) {
      return {
        tool_call_id: recordId,
        tool_name: review.toolName,
        service: review.mcpServer,
        output: sanitizeFreeViewData(review.output),
      };
    }
    for (const record of sources.rawArchiveRecords ?? []) {
      if (record.kind !== "tool.result" || !isRecord(record.payload)) continue;
      const payload = record.payload;
      if (payload.tool_call_id !== recordId) continue;
      if (payload.status !== "success") continue;
      if (payload.output === undefined || payload.output === null) continue;
      return {
        tool_call_id: recordId,
        tool_name: typeof payload.tool_name === "string" ? payload.tool_name : "",
        service: "",
        output: sanitizeFreeViewData(queryRecordOutput(payload.output)),
      };
    }
    return null;
  }

  function artifact(recordId: string): unknown | null {
    const found = sources.artifacts.find(
      (item) =>
        item.id === recordId &&
        item.session_id === sessionId &&
        item.tenant_id === tenantId,
    );
    if (!found) return null;
    return {
      id: found.id,
      artifact_type: found.artifact_type,
      title: found.title,
      summary: found.summary,
      payload: sanitizeFreeViewData(found.payload),
      status: found.status,
      revision: found.revision ?? 1,
      refs: found.refs ?? [],
      validation_state: found.validation_state ?? null,
      validation_report: found.validation_report
        ? sanitizeFreeViewData(found.validation_report)
        : null,
    };
  }

  function hotNote(recordId: string): unknown | null {
    if (recordId !== sessionId) return null;
    const envelope = sources.hotNote;
    const note = envelope?.note;
    if (!envelope || envelope.session_id !== sessionId || !note) return null;
    if (note.tenant_id !== undefined && note.tenant_id !== tenantId) return null;
    if (note.session_id !== undefined && note.session_id !== sessionId) return null;
    return {
      session_id: sessionId,
      version: note.version ?? envelope.version ?? null,
      revision_id: note.revision_id ?? null,
      content: sanitizeFreeViewData(note.content ?? null),
      content_sha256: note.content_sha256 ?? null,
      created_at: note.created_at ?? null,
    };
  }

  function teamBoard(recordId: string): unknown | null {
    if (recordId !== sessionId || !sources.teamBoard) return null;
    return {
      tasks: sanitizeFreeViewData(sources.teamBoard.tasks),
      messages: sanitizeFreeViewData(sources.teamBoard.messages),
    };
  }

  function memoryIndex(recordId: string): unknown | null {
    if (recordId !== sessionId) return null;
    const items = (sources.memoryIndexes ?? []).filter(
      (item) => item.session_id === sessionId && item.tenant_id === tenantId,
    );
    if (items.length === 0) return null;
    return {
      session_id: sessionId,
      indexes: items.map((item) => ({
        index_id: item.index_id,
        version: item.version ?? null,
        reason: item.reason ?? "",
        summary: item.summary ?? "",
        tags: [...(item.tags ?? [])],
        record_refs: (item.record_refs ?? []).map((ref) => ({
          record_id: ref.record_id ?? "",
          kind: ref.kind ?? "",
          sequence: ref.sequence ?? 0,
          role: ref.role ?? "",
        })),
        content_sha256: item.content_sha256 ?? null,
        actor_kind: item.actor_kind ?? null,
        actor_id: item.actor_id ?? null,
        created_at: item.created_at ?? null,
      })),
    };
  }

  function activityTimeline(recordId: string): unknown | null {
    if (recordId !== sessionId) return null;
    return {
      session_id: sessionId,
      entries: (sources.activities ?? []).map((entry) => ({
        id: entry.id,
        kind: entry.kind,
        actor_kind: entry.actorKind ?? null,
        actor_id: entry.actorId ?? null,
        title: entry.title ?? "",
        detail: entry.detail ?? "",
        created_at: entry.createdAt ?? null,
      })),
    };
  }

  function reviewRecord(recordId: string): unknown | null {
    if (recordId !== sessionId) return null;
    interface ReviewItem {
      tool_call_id: string;
      tool_name: string;
      service: string;
      decision: string | null;
      reason: string;
      rule: string;
      review_mode: string | null;
      status: string;
      input: unknown;
      output: unknown;
      error: unknown;
      duration_ms: number | null;
    }
    const byId = new Map<string, ReviewItem>();
    for (const record of sources.rawArchiveRecords ?? []) {
      if (record.session_id && record.session_id !== sessionId) continue;
      if (!isRecord(record.payload)) continue;
      const payload = record.payload;
      if (typeof payload.tool_call_id !== "string" || !payload.tool_call_id) continue;
      const id = payload.tool_call_id;
      if (record.kind === "review.decided") {
        byId.set(id, {
          tool_call_id: id,
          tool_name: typeof payload.tool_name === "string" ? payload.tool_name : "",
          service: typeof payload.mcp_server === "string" ? payload.mcp_server : "",
          decision: typeof payload.decision === "string" ? payload.decision : null,
          reason: typeof payload.reason === "string" ? payload.reason : "",
          rule: typeof payload.rule === "string" ? payload.rule : "",
          review_mode: typeof payload.review_mode === "string" ? payload.review_mode : null,
          status: "reviewed",
          input: sanitizeFreeViewData(payload.input ?? null),
          output: null,
          error: null,
          duration_ms: null,
        });
      } else if (record.kind === "tool.result") {
        const existing = byId.get(id);
        if (!existing) continue;
        existing.status = typeof payload.status === "string" ? payload.status : existing.status;
        existing.output = payload.output !== undefined ? sanitizeFreeViewData(payload.output) : null;
        existing.error = payload.error !== undefined ? sanitizeFreeViewData(payload.error) : null;
        existing.duration_ms =
          typeof payload.duration_ms === "number" ? payload.duration_ms : existing.duration_ms;
      }
    }
    for (const review of sources.reviews) {
      byId.set(review.toolCallId, {
        tool_call_id: review.toolCallId,
        tool_name: review.toolName,
        service: review.mcpServer,
        decision: review.decision ?? null,
        reason: review.reason ?? "",
        rule: review.rule ?? "",
        review_mode: review.reviewMode ?? null,
        status: review.status,
        input: sanitizeFreeViewData(review.input ?? null),
        output: review.output !== undefined ? sanitizeFreeViewData(review.output) : null,
        error: review.error !== undefined ? sanitizeFreeViewData(review.error) : null,
        duration_ms: review.durationMs ?? null,
      });
    }
    if (byId.size === 0) return null;
    return { session_id: sessionId, reviews: [...byId.values()] };
  }

  function validationReport(recordId: string): unknown | null {
    if (recordId !== sessionId) return null;
    const artifacts = sources.artifacts
      .filter(
        (item) => item.session_id === sessionId && item.tenant_id === tenantId,
      )
      .map((item) => ({
        id: item.id,
        artifact_type: item.artifact_type,
        title: item.title,
        validation_state: item.validation_state ?? "unverified",
        validation_report: item.validation_report
          ? sanitizeFreeViewData(item.validation_report)
          : null,
        status: item.status,
        revision: item.revision ?? 1,
      }));
    interface ValidationItem {
      tool_call_id: string;
      tool_name: string;
      service: string;
      validation: unknown;
    }
    const byId = new Map<string, ValidationItem>();
    for (const record of sources.rawArchiveRecords ?? []) {
      if (record.session_id && record.session_id !== sessionId) continue;
      if (record.kind !== "tool.result" || !isRecord(record.payload)) continue;
      const payload = record.payload;
      if (typeof payload.tool_call_id !== "string" || !payload.tool_call_id) continue;
      if (payload.status !== "success" || !isRecord(payload.output)) continue;
      if (!("validation" in payload.output) || payload.output.validation == null) continue;
      byId.set(payload.tool_call_id, {
        tool_call_id: payload.tool_call_id,
        tool_name: typeof payload.tool_name === "string" ? payload.tool_name : "",
        service: "",
        validation: sanitizeFreeViewData(payload.output.validation),
      });
    }
    for (const review of sources.reviews) {
      if (review.status !== "success" || !isRecord(review.output)) continue;
      if (!("validation" in review.output) || review.output.validation == null) continue;
      byId.set(review.toolCallId, {
        tool_call_id: review.toolCallId,
        tool_name: review.toolName,
        service: review.mcpServer,
        validation: sanitizeFreeViewData(review.output.validation),
      });
    }
    if (artifacts.length === 0 && byId.size === 0) return null;
    return {
      session_id: sessionId,
      artifacts,
      query_records: [...byId.values()],
    };
  }

  function lookup(kind: FreeViewDataRefKind, recordId: string): unknown | null {
    switch (kind) {
      case "query_record":
        return queryRecord(recordId);
      case "artifact":
        return artifact(recordId);
      case "hot_note":
        return hotNote(recordId);
      case "team_board":
        return teamBoard(recordId);
      case "memory_index":
        return memoryIndex(recordId);
      case "activity_timeline":
        return activityTimeline(recordId);
      case "review_record":
        return reviewRecord(recordId);
      case "validation_report":
        return validationReport(recordId);
    }
  }

  return (refs) => {
    if (!sessionId || !tenantId || refs.length === 0) {
      return { ok: false, data: null };
    }
    const records: FreeViewResolvedRecord[] = [];
    const resolvedRefs: string[] = [];
    for (const raw of refs) {
      const parsed = parseDataRef(raw);
      if (!parsed) return { ok: false, data: null };
      const data = lookup(parsed.kind, parsed.recordId);
      if (data === null) return { ok: false, data: null };
      resolvedRefs.push(parsed.ref);
      records.push({
        ref: parsed.ref,
        kind: parsed.kind,
        id: parsed.recordId,
        data,
      });
    }
    const injected: FreeViewInjectedData = { refs: resolvedRefs, records };
    return { ok: true, data: injected };
  };
}
