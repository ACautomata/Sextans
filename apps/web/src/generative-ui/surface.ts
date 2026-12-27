// Display surfaces for generated interfaces: message stream by default, or one
// of the context/collaboration detail regions. Every detail surface is bound to
// a task-scoped authoritative dataRef so an interface cannot cross regions or
// tasks, and native status/conclusions stay rendered by the host components.
import type { InterfaceDescriptor, InterfaceSurface } from "@sextans/api-client";
import { parseDataRef, type FreeViewDataRefKind } from "./free-view/data";

export const INTERFACE_SURFACES: readonly InterfaceSurface[] = [
  "message",
  "hot_note",
  "memory_index",
  "activity_timeline",
  "team_board",
  "review_detail",
  "validation_detail",
];

/** The authoritative record kind each detail surface must reference (by task id). */
export const SURFACE_REFERENCE_KINDS: Partial<Record<InterfaceSurface, FreeViewDataRefKind>> = {
  hot_note: "hot_note",
  memory_index: "memory_index",
  activity_timeline: "activity_timeline",
  team_board: "team_board",
  review_detail: "review_record",
  validation_detail: "validation_report",
};

export function isInterfaceSurface(value: unknown): value is InterfaceSurface {
  return typeof value === "string" && (INTERFACE_SURFACES as readonly string[]).includes(value);
}

export function descriptorSurface(
  descriptor: InterfaceDescriptor | null | undefined,
): InterfaceSurface {
  return descriptor && isInterfaceSurface(descriptor.surface) ? descriptor.surface : "message";
}

export function surfaceRequiresBinding(surface: InterfaceSurface): boolean {
  return SURFACE_REFERENCE_KINDS[surface] !== undefined;
}

/** True when one dataRef set names this surface's authoritative record of the current task. */
export function surfaceBindingMatched(
  surface: InterfaceSurface,
  dataRefs: readonly string[],
  sessionId: string | null,
): boolean {
  const kind = SURFACE_REFERENCE_KINDS[surface];
  if (!kind) return true;
  if (!sessionId) return false;
  return dataRefs.some((ref) => {
    const parsed = parseDataRef(ref);
    return parsed?.kind === kind && parsed.recordId === sessionId;
  });
}
