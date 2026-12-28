// Deprecated display surfaces. New interfaces always render in the message
// stream; these values are retained only to parse and replay archived surface
// records read-only. `surfaceBindingMatched` is a legacy replay task-isolation
// check, not a presentation rule for new interfaces.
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

const SURFACE_REFERENCE_KINDS: Partial<Record<InterfaceSurface, FreeViewDataRefKind>> = {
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

/** Legacy replay only: an archived detail surface must not cross task boundaries. */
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
