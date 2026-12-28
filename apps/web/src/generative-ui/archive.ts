// Rebuilds generated-interface records from the raw archive so a page refresh
// can restore previously rendered interfaces through the existing REST route.
import type {
  InterfaceDescriptor,
  InterfaceSurface,
  PresentationDecision,
  RawArchiveRecord,
} from "@sextans/api-client";
import { isInterfaceSurface } from "./surface";
import type { GeneratedInterfaceRecord } from "./types";

function asDescriptor(value: unknown): InterfaceDescriptor | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const candidate = value as Record<string, unknown>;
  if (typeof candidate.program !== "string") return null;
  const surface: InterfaceSurface = isInterfaceSurface(candidate.surface)
    ? candidate.surface
    : "message";
  const rawSourceIds = candidate.source_tool_call_ids;
  const sourceToolCallIds =
    Array.isArray(rawSourceIds) &&
    rawSourceIds.every(
      (item) => typeof item === "string" && item.trim().length > 0,
    )
      ? (rawSourceIds as string[])
      : [];
  return {
    schema_version: typeof candidate.schema_version === "string" ? candidate.schema_version : "",
    kind: typeof candidate.kind === "string" ? candidate.kind : "",
    library: typeof candidate.library === "string" ? candidate.library : "",
    library_version:
      typeof candidate.library_version === "string" ? candidate.library_version : "",
    program: candidate.program,
    surface,
    source_tool_call_ids: sourceToolCallIds,
  };
}

function asDecision(value: unknown): PresentationDecision {
  return value === "downgrade" || value === "deny" ? value : "allow";
}

export function interfacesFromArchive(
  records: RawArchiveRecord[] | null | undefined,
): GeneratedInterfaceRecord[] {
  if (!records || records.length === 0) return [];
  const seen = new Set<string>();
  const interfaces: GeneratedInterfaceRecord[] = [];
  for (const record of records) {
    if (record.kind !== "tool.result") continue;
    const payload = record.payload;
    if (!payload || payload.tool_name !== "generate_interface" || payload.status !== "success") {
      continue;
    }
    const output = payload.output;
    if (!output || typeof output !== "object" || Array.isArray(output)) continue;
    const candidate = output as Record<string, unknown>;
    const descriptor = asDescriptor(candidate.descriptor);
    if (!descriptor) continue;
    const toolCallId = typeof payload.tool_call_id === "string" ? payload.tool_call_id : "";
    const interfaceId =
      typeof candidate.interface_id === "string" && candidate.interface_id
        ? candidate.interface_id
        : toolCallId || record.id;
    if (seen.has(interfaceId)) continue;
    seen.add(interfaceId);
    const presentation =
      candidate.presentation && typeof candidate.presentation === "object"
        ? (candidate.presentation as Record<string, unknown>)
        : {};
    interfaces.push({
      interfaceId,
      toolCallId,
      descriptor,
      decision: asDecision(presentation.decision),
      reason: typeof presentation.reason === "string" ? presentation.reason : "",
      rule: typeof presentation.rule === "string" ? presentation.rule : undefined,
      code: typeof presentation.code === "string" ? presentation.code : null,
      archived: true,
    });
  }
  return interfaces;
}

export function mergeInterfaces(
  live: GeneratedInterfaceRecord[],
  archived: GeneratedInterfaceRecord[],
): GeneratedInterfaceRecord[] {
  if (archived.length === 0) return live;
  if (live.length === 0) return archived;
  const merged = new Map<string, GeneratedInterfaceRecord>();
  for (const record of archived) merged.set(record.interfaceId, record);
  for (const record of live) {
    const existing = merged.get(record.interfaceId);
    merged.set(
      record.interfaceId,
      existing?.archived && !record.archived ? { ...record, archived: true } : record,
    );
  }
  return [...merged.values()];
}
