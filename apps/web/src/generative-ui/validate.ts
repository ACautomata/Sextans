// Strict client-side validation before rendering a generated interface. The
// backend only has a keyword check; the OpenUI parser is the authoritative
// structural validator (root, component/function existence, required and typed
// arguments, statements). Any failure degrades to plain text upstream.
import {
  createParser,
  type ElementNode,
  type Library,
  type ParseResult,
} from "@openuidev/react-lang";
import type { InterfaceDescriptor, InterfaceSurface } from "@sextans/api-client";
import { FREE_VIEW_COMPONENT, validateFreeViewHtml } from "./free-view/policy";
import { normalizeDataRef, parseDataRef } from "./free-view/data";
import { INTERFACE_SURFACES } from "./surface";
import { detectInlineFreeViewData } from "./free-view/inline-data";
import {
  ALLOWED_ACTIONS,
  BANNED_TERMS,
  BUILTIN_FUNCTIONS,
  DENIED_ACTIONS,
  INTERFACE_KIND,
  INTERFACE_SCHEMA_VERSION,
  LIBRARY_NAME,
  LIBRARY_VERSION,
  NON_DETERMINISTIC_FUNCTIONS,
  PROGRAM_MAX_CHARS,
  generativeLibrary,
} from "./library";

export type InterfaceFailureCode =
  | "envelope_invalid"
  | "unsupported_version"
  | "program_too_large"
  | "statement_forbidden"
  | "non_deterministic"
  | "action_forbidden"
  | "unknown_function"
  | "unknown_component"
  | "banned_term"
  | "parse_error"
  | "no_root"
  | "unresolved"
  | "orphaned"
  | "missing_data_ref"
  | "invalid_data_ref"
  | "free_view_url"
  | "inline_data";

export interface InterfaceValidationFailure {
  ok: false;
  code: InterfaceFailureCode;
  detail: string;
}

export type InterfaceValidation =
  | { ok: true; program: string; result: ParseResult; dataRefs: string[] }
  | InterfaceValidationFailure;

const AT_SYMBOL = /@([A-Za-z_][A-Za-z0-9_]*)/g;
const COMPONENT_CALL = /(?<![A-Za-z0-9_@.$])([A-Z][A-Za-z0-9_]*)\s*\(/g;
const FORBIDDEN_STATEMENT = /\b(?:Query|Mutation)\s*\(/;
const NON_DETERMINISTIC_CALL = new RegExp(
  `@?(${NON_DETERMINISTIC_FUNCTIONS.join("|")})\\s*\\(`,
);

function fail(code: InterfaceFailureCode, detail: string): InterfaceValidationFailure {
  return { ok: false, code, detail };
}

function walkElementNodes(node: unknown, visit: (element: ElementNode) => void): void {
  if (!node || typeof node !== "object") return;
  if (Array.isArray(node)) {
    for (const item of node) walkElementNodes(item, visit);
    return;
  }
  const record = node as Record<string, unknown>;
  if (record.type === "element" && typeof record.typeName === "string") {
    visit(node as ElementNode);
  }
  for (const value of Object.values(record)) {
    if (value && typeof value === "object") walkElementNodes(value, visit);
  }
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
        `HtmlView must read task data from window.__SEXTANS_DATA__ instead of inlining it (${inlineData.kind})`,
      );
    }
  });
  return { failure, dataRefs };
}

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function bannedTermPatterns(): Array<{ term: string; pattern: RegExp }> {
  return BANNED_TERMS.map((term) => ({
    term,
    pattern: new RegExp(
      `(?<![A-Za-z0-9_])${term.split(/\s+/).map(escapeRegExp).join("\\s+")}(?![A-Za-z0-9_])`,
      "i",
    ),
  }));
}

interface ProgramParts {
  code: string;
  literals: string[];
}

function splitProgram(source: string): ProgramParts {
  const codeParts: string[] = [];
  const literals: string[] = [];
  let index = 0;
  while (index < source.length) {
    const char = source[index];
    if (char !== '"') {
      codeParts.push(char);
      index += 1;
      continue;
    }
    index += 1;
    let buffer = "";
    while (index < source.length) {
      const current = source[index];
      if (current === "\\" && index + 1 < source.length) {
        const escaped = source[index + 1];
        if (escaped === "n" || escaped === "t" || escaped === "r") {
          buffer += " ";
          index += 2;
        } else if (escaped === "u" && index + 5 < source.length) {
          const digits = source.slice(index + 2, index + 6);
          if (/^[0-9a-fA-F]{4}$/.test(digits)) {
            buffer += String.fromCharCode(Number.parseInt(digits, 16));
            index += 6;
          } else {
            buffer += escaped;
            index += 2;
          }
        } else {
          buffer += escaped;
          index += 2;
        }
        continue;
      }
      if (current === '"') {
        index += 1;
        break;
      }
      buffer += current;
      index += 1;
    }
    literals.push(buffer);
    codeParts.push('""');
  }
  return { code: codeParts.join(""), literals };
}

let cachedParser: { library: Library; parser: ReturnType<typeof createParser> } | null = null;

function parserFor(library: Library) {
  if (cachedParser?.library !== library) {
    cachedParser = { library, parser: createParser(library.toJSONSchema(), library.root) };
  }
  return cachedParser.parser;
}

export function validateDescriptor(value: unknown): {
  ok: true;
  descriptor: InterfaceDescriptor;
} | InterfaceValidationFailure {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return fail("envelope_invalid", "descriptor is not an object");
  }
  const candidate = value as Record<string, unknown>;
  const { schema_version, kind, library, library_version, program } = candidate;
  if (
    typeof schema_version !== "string" ||
    typeof kind !== "string" ||
    typeof library !== "string" ||
    typeof library_version !== "string" ||
    typeof program !== "string"
  ) {
    return fail("envelope_invalid", "descriptor fields are missing or not strings");
  }
  const surface = candidate.surface === undefined ? "message" : candidate.surface;
  if (
    typeof surface !== "string" ||
    !(INTERFACE_SURFACES as readonly string[]).includes(surface)
  ) {
    return fail("envelope_invalid", "descriptor surface is not supported");
  }
  if (
    schema_version !== INTERFACE_SCHEMA_VERSION ||
    kind !== INTERFACE_KIND ||
    library !== LIBRARY_NAME ||
    library_version !== LIBRARY_VERSION
  ) {
    return fail("unsupported_version", "descriptor envelope version is not supported");
  }
  if (program.length === 0) {
    return fail("envelope_invalid", "program is empty");
  }
  if (program.length > PROGRAM_MAX_CHARS) {
    return fail("program_too_large", "program exceeds the size limit");
  }
  return {
    ok: true,
    descriptor: {
      schema_version,
      kind,
      library,
      library_version,
      program,
      surface: surface as InterfaceSurface,
    },
  };
}

export function validateProgram(
  program: string,
  library: Library = generativeLibrary,
): InterfaceValidation {
  if (program.length > PROGRAM_MAX_CHARS) {
    return fail("program_too_large", "program exceeds the size limit");
  }
  const parts = splitProgram(program);
  if (FORBIDDEN_STATEMENT.test(parts.code)) {
    return fail("statement_forbidden", "program contains Query or Mutation");
  }
  const nonDeterministic = NON_DETERMINISTIC_CALL.exec(parts.code);
  if (nonDeterministic) {
    return fail("non_deterministic", `program uses @${nonDeterministic[1]}`);
  }
  const allowedActions = new Set<string>(ALLOWED_ACTIONS);
  const deniedActions = new Set<string>(DENIED_ACTIONS);
  const builtinFunctions = new Set<string>(BUILTIN_FUNCTIONS);
  const functions = new Set(Object.keys(library.functions ?? {}));
  for (const match of parts.code.matchAll(AT_SYMBOL)) {
    const name = match[1];
    if (allowedActions.has(name) || functions.has(name) || builtinFunctions.has(name)) continue;
    if (deniedActions.has(name)) {
      return fail("action_forbidden", `program uses @${name}`);
    }
    return fail("unknown_function", `program uses @${name}`);
  }
  const components = new Set(Object.keys(library.components));
  for (const match of parts.code.matchAll(COMPONENT_CALL)) {
    const name = match[1];
    if (!components.has(name)) {
      return fail("unknown_component", `program uses component ${name}`);
    }
  }
  for (const { term, pattern } of bannedTermPatterns()) {
    if (parts.literals.some((literal) => pattern.test(literal))) {
      return fail("banned_term", `visible text contains ${term}`);
    }
  }
  let result: ParseResult;
  try {
    result = parserFor(library).parse(program) as ParseResult;
  } catch {
    return fail("parse_error", "parser rejected the program");
  }
  const errors = result.meta?.errors ?? [];
  if (errors.some((error) => error.code === "no-root")) {
    return fail("no_root", "program does not define a root component");
  }
  if (errors.some((error) => error.component === FREE_VIEW_COMPONENT && error.path === "/dataRef")) {
    return fail("missing_data_ref", "HtmlView requires a non-empty dataRef");
  }
  if (errors.length > 0) {
    const first = errors[0];
    if (first.code === "unknown-component") {
      return fail("unknown_component", first.message);
    }
    if (first.code === "unknown-function") {
      return fail("unknown_function", first.message);
    }
    return fail("parse_error", first.code);
  }
  if (!result.root || result.meta?.incomplete) {
    return fail("no_root", "program is incomplete or has no root component");
  }
  if ((result.meta?.unresolved ?? []).length > 0) {
    return fail("unresolved", "program references undefined names");
  }
  if ((result.meta?.orphaned ?? []).length > 0) {
    return fail("orphaned", "program contains unreferenced statements");
  }
  if ((result.queryStatements ?? []).length > 0 || (result.mutationStatements ?? []).length > 0) {
    return fail("statement_forbidden", "program contains Query or Mutation");
  }
  const freeView = validateFreeViewElements(result.root);
  if (freeView.failure) return freeView.failure;
  return { ok: true, program, result, dataRefs: freeView.dataRefs };
}

export function validateInterface(
  descriptor: unknown,
  library: Library = generativeLibrary,
): InterfaceValidation {
  const envelope = validateDescriptor(descriptor);
  if (!envelope.ok) return envelope;
  return validateProgram(envelope.descriptor.program, library);
}
