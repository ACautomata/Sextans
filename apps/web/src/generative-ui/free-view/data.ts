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
