// Associates generated interfaces with the query record (tool call) they
// present. Controlled query-record interfaces bind through the descriptor's
// `source_tool_call_ids` source annotation; legacy interfaces may still bind
// through free view `dataRef` (`query_record:<tool_call_id>`) for archive replay.
// Interfaces referencing exactly one query record replace that record's
// heuristic display while native review and validation states stay rendered
// beside them. Everything else stays a standalone generated interface in the
// message stream.
import type { InterfaceDescriptor } from "@sextans/api-client";
import { normalizeDataRef, parseDataRef } from "./legacy/data";
import { FREE_VIEW_COMPONENT } from "./legacy/policy";
import { splitProgram, walkElementNodes } from "./program-source";
import type { GeneratedInterfaceRecord } from "./types";
import { validateInterface } from "./validate";
import {
  isLegacyFreeViewProgram,
  validateLegacyInterface,
} from "./legacy/validate";

export interface QueryRecordInterfaceBinding {
  byRecord: Map<string, GeneratedInterfaceRecord>;
  standalone: GeneratedInterfaceRecord[];
}

/**
 * The query record ids a generated interface presents. `source_tool_call_ids`
 * takes precedence (new controlled path); legacy `dataRef` values are the
 * fallback for archived interfaces without source annotations.
 */
export function queryRecordIdsFor(
  descriptor: InterfaceDescriptor,
  archived = false,
): string[] {
  const annotated = Array.isArray(descriptor.source_tool_call_ids)
    ? descriptor.source_tool_call_ids.filter(
        (id): id is string => typeof id === "string" && id.trim().length > 0,
      )
    : [];
  if (annotated.length > 0) {
    const unique: string[] = [];
    for (const id of annotated) {
      if (!unique.includes(id)) unique.push(id);
    }
    return unique;
  }
  if (!archived || !isLegacyFreeViewProgram(descriptor.program)) return [];
  const ids: string[] = [];
  const add = (ref: string) => {
    const parsed = parseDataRef(ref);
    if (parsed?.kind !== "query_record") return;
    if (!ids.includes(parsed.recordId)) ids.push(parsed.recordId);
  };
  const validation = validateLegacyInterface(descriptor);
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
  if (record.archived !== true && isLegacyFreeViewProgram(record.descriptor.program)) {
    return false;
  }
  return (record.archived === true ? validateLegacyInterface : validateInterface)(record.descriptor).ok;
}

export function bindQueryRecordInterfaces(
  interfaces: readonly GeneratedInterfaceRecord[],
): QueryRecordInterfaceBinding {
  const byRecord = new Map<string, GeneratedInterfaceRecord>();
  const standalone: GeneratedInterfaceRecord[] = [];
  for (const record of interfaces) {
    const ids = queryRecordIdsFor(record.descriptor, record.archived === true);
    if (ids.length === 1) {
      // A later interface for the same record replaces the earlier display.
      byRecord.set(ids[0], record);
    } else {
      standalone.push(record);
    }
  }
  return { byRecord, standalone };
}
