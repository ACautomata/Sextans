// Validation for read-only replay of archived interfaces (loaded from the raw
// archive, never live SSE events). Rebuilds legacy free-view dataRef extraction
// and policy checks against legacyLibrary; new paths never call this module.
import type { ElementNode } from "@openuidev/react-lang";
import {
  fail,
  validateDescriptor,
  validateProgramStructure,
  type InterfaceValidation,
  type InterfaceValidationFailure,
} from "../validate";
import { splitProgram, walkElementNodes } from "../program-source";
import { normalizeDataRef, parseDataRef } from "./data";
import { legacyLibrary } from "./library";
import { FREE_VIEW_COMPONENT, validateFreeViewHtml } from "./policy";
import { detectInlineFreeViewData } from "./inline-data";

const LEGACY_HTML_VIEW_CALL = new RegExp(`(?<![A-Za-z0-9_@.$])${FREE_VIEW_COMPONENT}\\b`);

/** True when the program calls HtmlView outside string literals. */
export function isLegacyFreeViewProgram(program: string): boolean {
  return LEGACY_HTML_VIEW_CALL.test(splitProgram(program).code);
}

function validateFreeViewElements(root: ElementNode): {
  failure: InterfaceValidationFailure | null;
  dataRefs: string[];
} {
  let failure: InterfaceValidationFailure | null = null;
  const dataRefs: string[] = [];
  walkElementNodes(root, (element) => {
    if (failure || element.typeName !== FREE_VIEW_COMPONENT) return;
    const refs = normalizeDataRef(element.props.dataRef);
    if (!refs) {
      failure = fail("missing_data_ref", "HtmlView requires a non-empty dataRef");
      return;
    }
    for (const ref of refs) {
      if (!parseDataRef(ref)) {
        failure = fail(
          "invalid_data_ref",
          "HtmlView dataRef must be kind:record-id for a supported record kind",
        );
        return;
      }
      if (!dataRefs.includes(ref)) dataRefs.push(ref);
    }
    const html = element.props.html;
    if (typeof html !== "string") return;
    const htmlCheck = validateFreeViewHtml(html);
    if (!htmlCheck.ok) {
      failure = fail(
        "free_view_url",
        `HtmlView uses an external URL outside the pinned allowlist: ${htmlCheck.url}`,
      );
      return;
    }
    const inlineData = detectInlineFreeViewData(html);
    if (inlineData) {
      failure = fail(
        "inline_data",
        `HtmlView must read task data from the injected data object instead of inlining it (${inlineData.kind})`,
      );
    }
  });
  return { failure, dataRefs };
}

export function validateLegacyProgram(program: string): InterfaceValidation {
  const structure = validateProgramStructure(program, legacyLibrary, {
    legacyFreeView: true,
  });
  if (!structure.ok || !structure.result.root) return structure;
  const freeView = validateFreeViewElements(structure.result.root);
  if (freeView.failure) return freeView.failure;
  return { ...structure, dataRefs: freeView.dataRefs };
}

export function validateLegacyInterface(
  descriptor: unknown,
): InterfaceValidation {
  const envelope = validateDescriptor(descriptor);
  if (!envelope.ok) return envelope;
  return validateLegacyProgram(envelope.descriptor.program);
}
