// Strict client-side validation before rendering a generated interface. The
// OpenUI parser is the authoritative structural validator (root, component and
// function existence, required and typed arguments, statements). New interfaces
// reject the retired free view and dataRef outright; legacy archive replay uses
// validateLegacyInterface from ./legacy/validate instead.
import {
  createParser,
  type Library,
  type ParseResult,
} from "@openuidev/react-lang";
import type { InterfaceDescriptor, InterfaceSurface } from "@sextans/api-client";
import { INTERFACE_SURFACES } from "./surface";
import { splitProgram } from "./program-source";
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
  | "free_view_forbidden"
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
const RETIRED_FREE_VIEW_CALL = /(?<![A-Za-z0-9_@.$])HtmlView\b/;
const RETIRED_DATA_REF = /\bdataRef\b|\b__SEXTANS_DATA__\b/;

export function fail(
  code: InterfaceFailureCode,
  detail: string,
): InterfaceValidationFailure {
  return { ok: false, code, detail };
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

const BANNED_PATTERNS = bannedTermPatterns();

const parserCache = new WeakMap<Library, ReturnType<typeof createParser>>();

function parserFor(library: Library) {
  let parser = parserCache.get(library);
  if (!parser) {
    parser = createParser(library.toJSONSchema(), library.root);
    parserCache.set(library, parser);
  }
  return parser;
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
  const rawSourceIds = candidate.source_tool_call_ids;
  if (
    rawSourceIds !== undefined &&
    (!Array.isArray(rawSourceIds) ||
      rawSourceIds.some(
        (item) => typeof item !== "string" || item.trim().length === 0,
      ))
  ) {
    return fail(
      "envelope_invalid",
      "source_tool_call_ids must be an array of non-empty strings",
    );
  }
  const sourceToolCallIds: string[] = Array.isArray(rawSourceIds)
    ? (rawSourceIds as string[])
    : [];
  return {
    ok: true,
    descriptor: {
      schema_version,
      kind,
      library,
      library_version,
      program,
      surface: surface as InterfaceSurface,
      source_tool_call_ids: sourceToolCallIds,
    },
  };
}

/** Shared deterministic and parser structure checks for new and legacy paths. */
export function validateProgramStructure(
  program: string,
  library: Library,
  options: { legacyFreeView?: boolean } = {},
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
  for (const { term, pattern } of BANNED_PATTERNS) {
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
  if (
    options.legacyFreeView &&
    errors.some((error) => error.component === "HtmlView" && error.path === "/dataRef")
  ) {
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
  return { ok: true, program, result, dataRefs: [] };
}

export function validateProgram(
  program: string,
  library: Library = generativeLibrary,
): InterfaceValidation {
  if (program.length > PROGRAM_MAX_CHARS) {
    return fail("program_too_large", "program exceeds the size limit");
  }
  const code = splitProgram(program).code;
  if (RETIRED_FREE_VIEW_CALL.test(code) || RETIRED_DATA_REF.test(code)) {
    return fail(
      "free_view_forbidden",
      "free view and dataRef are retired for new interfaces",
    );
  }
  return validateProgramStructure(program, library);
}

export function validateInterface(
  descriptor: unknown,
  library: Library = generativeLibrary,
): InterfaceValidation {
  const envelope = validateDescriptor(descriptor);
  if (!envelope.ok) return envelope;
  return validateProgram(envelope.descriptor.program, library);
}
