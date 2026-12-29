// Associates generated interfaces with the artifact they present. New controlled
// interfaces bind through `descriptor.source_tool_call_ids` resolved against the
// producing tool calls of current artifacts (never via host data injection);
// legacy free-view interfaces without source annotations keep `dataRef` binding
// for read-only archive replay.
import type { RawArchiveRecord } from "@sextans/api-client";
import type { ReviewRecord } from "../stream";
import type { FreeViewDataResolver } from "./legacy/data";
import { parseDataRef } from "./legacy/data";
import { freeViewLiteralDataRefs } from "./program-source";
import type { GeneratedInterfaceRecord } from "./types";

export interface ArtifactGeneratedDisplay {
  record: GeneratedInterfaceRecord;
  onContinueAsking?: (text: string) => void | boolean | Promise<void | boolean>;
  resolveFreeViewData?: FreeViewDataResolver;
}

export interface ArtifactInterfaceBinding {
  /** Exactly one artifact => the latest generated interface bound to that artifact. */
  byArtifactId: Map<string, GeneratedInterfaceRecord>;
  /** Interfaces that are not bound to a single current artifact. */
  standalone: GeneratedInterfaceRecord[];
}

/** Artifact ids referenced by legacy free-view dataRef literals (deduplicated). */
function artifactDataRefIds(program: string): string[] {
  const ids: string[] = [];
  for (const ref of freeViewLiteralDataRefs(program)) {
    const parsed = parseDataRef(ref);
    if (!parsed || parsed.kind !== "artifact") continue;
    if (!ids.includes(parsed.recordId)) ids.push(parsed.recordId);
  }
  return ids;
}

function sourceToolCallIds(descriptor: GeneratedInterfaceRecord["descriptor"]): string[] {
  if (!Array.isArray(descriptor.source_tool_call_ids)) return [];
  const ids: string[] = [];
  for (const item of descriptor.source_tool_call_ids) {
    if (typeof item !== "string" || !item.trim() || ids.includes(item)) continue;
    ids.push(item);
  }
  return ids;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function artifactIdFromOutput(output: unknown, depth = 0): string | null {
  const record = asRecord(output);
  if (!record || depth > 2) return null;
  if (typeof record.artifact_identity === "string" && record.artifact_identity) {
    return record.artifact_identity;
  }
  const card = asRecord(record.artifact_card);
  if (card && typeof card.artifact_id === "string" && card.artifact_id) {
    return card.artifact_id;
  }
  return artifactIdFromOutput(record.data, depth + 1);
}

/**
 * Maps producing tool_call_ids to the persisted artifact ids they created, using
 * live tool results, artifact.created annotations and raw archive tool.result
 * `artifact_identity` (so bindings survive a full page refresh).
 */
export function buildArtifactToolCallMap({
  reviews = [],
  rawArchiveRecords = null,
  artifacts = [],
}: {
  reviews?: readonly ReviewRecord[];
  rawArchiveRecords?: readonly RawArchiveRecord[] | null;
  artifacts?: readonly { id: string; tool_call_id?: string | null }[];
}): Map<string, string> {
  const map = new Map<string, string>();
  for (const review of reviews) {
    if (!review.toolCallId) continue;
    const artifactId = artifactIdFromOutput(review.output);
    if (artifactId) map.set(review.toolCallId, artifactId);
  }
  for (const record of rawArchiveRecords ?? []) {
    if (record.kind !== "tool.result") continue;
    const payload = record.payload;
    const toolCallId =
      typeof payload.tool_call_id === "string" && payload.tool_call_id
        ? payload.tool_call_id
        : record.correlation_id ?? "";
    if (!toolCallId) continue;
    const artifactId =
      typeof payload.artifact_identity === "string" && payload.artifact_identity
        ? payload.artifact_identity
        : artifactIdFromOutput(payload.output);
    if (artifactId) map.set(toolCallId, artifactId);
  }
  for (const artifact of artifacts) {
    if (typeof artifact.tool_call_id === "string" && artifact.tool_call_id) {
      map.set(artifact.tool_call_id, artifact.id);
    }
  }
  return map;
}

/**
 * Binds interfaces that resolve to exactly one current artifact to that artifact
 * (the latest interface wins). Controlled interfaces use `source_tool_call_ids`
 * via `toolCallArtifactIds`; interfaces resolving to several artifacts or none
 * stay standalone in the message stream so one view never hijacks two cards.
 */
export function bindArtifactInterfaces(
  records: readonly GeneratedInterfaceRecord[],
  artifacts: readonly { id: string }[],
  options: { toolCallArtifactIds?: ReadonlyMap<string, string> } = {},
): ArtifactInterfaceBinding {
  const artifactIds = new Set(artifacts.map((artifact) => artifact.id));
  const byArtifactId = new Map<string, GeneratedInterfaceRecord>();
  const standalone: GeneratedInterfaceRecord[] = [];
  for (const record of records) {
    const annotated = sourceToolCallIds(record.descriptor);
    let ids: string[];
    if (annotated.length > 0) {
      const matched: string[] = [];
      for (const id of annotated) {
        const artifactId = options.toolCallArtifactIds?.get(id);
        if (!artifactId || !artifactIds.has(artifactId) || matched.includes(artifactId)) continue;
        matched.push(artifactId);
      }
      ids = matched;
    } else if (record.archived === true) {
      ids = artifactDataRefIds(record.descriptor.program).filter((id) => artifactIds.has(id));
    } else {
      ids = [];
    }
    if (ids.length === 1) {
      byArtifactId.set(ids[0], record);
    } else {
      standalone.push(record);
    }
  }
  return { byArtifactId, standalone };
}
