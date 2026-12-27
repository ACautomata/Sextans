// Associates generated interfaces with the query record (tool call) they
// present. A free view opts into a query record through its `dataRef`
// (`query_record:<tool_call_id>`); interfaces that reference exactly one query
// record replace that record's heuristic display while native review and
// validation states stay rendered beside them. Everything else stays a
// standalone generated interface.
import type { InterfaceDescriptor } from "@sextans/api-client";
import { normalizeDataRef, parseDataRef } from "./free-view/data";
import { FREE_VIEW_COMPONENT } from "./free-view/policy";
import { splitProgram, walkElementNodes } from "./program-source";
import type { GeneratedInterfaceRecord } from "./types";
import { validateInterface } from "./validate";

export interface QueryRecordInterfaceBinding {
  byRecord: Map<string, GeneratedInterfaceRecord>;
  standalone: GeneratedInterfaceRecord[];
}

/**
 * The query record ids a generated interface presents through free view
 * `dataRef` values. Valid programs are read from the parsed program tree;
 * invalid programs still associate on literal `query_record:` references so a
 * failed interface degrades at its query record instead of disappearing.
 */
export function queryRecordIdsFor(descriptor: InterfaceDescriptor): string[] {
  const ids: string[] = [];
  const add = (ref: string) => {
    const parsed = parseDataRef(ref);
    if (parsed?.kind !== "query_record") return;
    if (!ids.includes(parsed.recordId)) ids.push(parsed.recordId);
  };
  const validation = validateInterface(descriptor);
  if (validation.ok) {
    walkElementNodes(validation.result.root, (element) => {
      if (element.typeName !== FREE_VIEW_COMPONENT) return;
      const refs = normalizeDataRef(element.props.dataRef);
      if (!refs) return;
      for (const ref of refs) add(ref);
    });
    return ids;
  }
  for (const literal of splitProgram(descriptor.program).literals) {
    add(literal);
  }
  return ids;
}

/** True when the validated descriptor can actually replace a query display. */
export function isGeneratedInterfaceUsable(record: GeneratedInterfaceRecord): boolean {
  if (record.decision !== "allow") return false;
  return validateInterface(record.descriptor).ok;
}

export function bindQueryRecordInterfaces(
  interfaces: readonly GeneratedInterfaceRecord[],
): QueryRecordInterfaceBinding {
  const byRecord = new Map<string, GeneratedInterfaceRecord>();
  const standalone: GeneratedInterfaceRecord[] = [];
  for (const record of interfaces) {
    const ids = queryRecordIdsFor(record.descriptor);
    if (ids.length === 1) {
      // A later interface for the same record replaces the earlier display.
      byRecord.set(ids[0], record);
    } else {
      standalone.push(record);
    }
  }
  return { byRecord, standalone };
}
