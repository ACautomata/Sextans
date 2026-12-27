// Associates generated interfaces with the artifact their free view reads via
// `dataRef: "artifact:<artifact_id>"`. The binding is derived only from the
// program's literal dataRef arguments and the artifact's stable id, so a
// generated interface is never mixed up between multiple artifacts/records.
import type { FreeViewDataResolver } from "./free-view/data";
import { parseDataRef } from "./free-view/data";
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

export function artifactDataRef(artifactId: string): string {
  return `artifact:${artifactId}`;
}

interface Token {
  kind: "string" | "ident" | "punct";
  value: string;
}

function tokenize(program: string): Token[] {
  const tokens: Token[] = [];
  let index = 0;
  while (index < program.length) {
    const char = program[index];
    if (/\s/.test(char)) {
      index += 1;
      continue;
    }
    if (char === '"') {
      let cursor = index + 1;
      let value = "";
      while (cursor < program.length) {
        const current = program[cursor];
        if (current === "\\" && cursor + 1 < program.length) {
          const escaped = program[cursor + 1];
          if (escaped === "n" || escaped === "t" || escaped === "r") {
            value += " ";
            cursor += 2;
          } else if (
            escaped === "u" &&
            /^[0-9a-fA-F]{4}$/.test(program.slice(cursor + 2, cursor + 6))
          ) {
            value += String.fromCharCode(Number.parseInt(program.slice(cursor + 2, cursor + 6), 16));
            cursor += 6;
          } else {
            value += escaped;
            cursor += 2;
          }
          continue;
        }
        if (current === '"') {
          cursor += 1;
          break;
        }
        value += current;
        cursor += 1;
      }
      tokens.push({ kind: "string", value });
      index = cursor;
      continue;
    }
    if (/[A-Za-z_$]/.test(char)) {
      let cursor = index + 1;
      while (cursor < program.length && /[A-Za-z0-9_$]/.test(program[cursor])) cursor += 1;
      tokens.push({ kind: "ident", value: program.slice(index, cursor) });
      index = cursor;
      continue;
    }
    tokens.push({ kind: "punct", value: char });
    index += 1;
  }
  return tokens;
}

function splitCallArguments(tokens: Token[], openIndex: number): Token[][] {
  const args: Token[][] = [];
  let current: Token[] = [];
  let depth = 0;
  for (let index = openIndex + 1; index < tokens.length; index += 1) {
    const token = tokens[index];
    if (token.kind === "punct") {
      if (token.value === "(" || token.value === "[" || token.value === "{") {
        depth += 1;
      } else if (token.value === ")" || token.value === "]" || token.value === "}") {
        if (token.value === ")" && depth === 0) {
          if (current.length > 0 || args.length > 0) args.push(current);
          return args;
        }
        depth -= 1;
      } else if (token.value === "," && depth === 0) {
        args.push(current);
        current = [];
        continue;
      }
    }
    current.push(token);
  }
  if (current.length > 0) args.push(current);
  return args;
}

function literalRefs(tokens: Token[]): string[] {
  if (tokens.length === 1 && tokens[0].kind === "string") return [tokens[0].value];
  if (
    tokens.length >= 2 &&
    tokens[0].kind === "punct" &&
    tokens[0].value === "[" &&
    tokens[tokens.length - 1].kind === "punct" &&
    tokens[tokens.length - 1].value === "]"
  ) {
    const refs: string[] = [];
    let depth = 0;
    for (const token of tokens.slice(1, -1)) {
      if (token.kind === "punct") {
        if (token.value === "(" || token.value === "[" || token.value === "{") depth += 1;
        else if (token.value === ")" || token.value === "]" || token.value === "}") depth -= 1;
      } else if (token.kind === "string" && depth === 0) {
        refs.push(token.value);
      }
    }
    return refs;
  }
  return [];
}

/** Extracts literal dataRef values passed to free-view components in a program. */
export function freeViewDataRefs(program: string): string[] {
  const tokens = tokenize(program);
  const refs: string[] = [];
  for (let index = 0; index < tokens.length - 1; index += 1) {
    const token = tokens[index];
    const next = tokens[index + 1];
    if (token.kind !== "ident" || token.value !== "HtmlView") continue;
    if (next.kind !== "punct" || next.value !== "(") continue;
    const args = splitCallArguments(tokens, index + 1);
    if (args.length < 2) continue;
    refs.push(...literalRefs(args[1]));
  }
  return refs;
}

/** Artifact ids referenced by a program's free-view dataRef literals (deduplicated). */
export function artifactDataRefIds(program: string): string[] {
  const ids: string[] = [];
  for (const ref of freeViewDataRefs(program)) {
    const parsed = parseDataRef(ref);
    if (!parsed || parsed.kind !== "artifact") continue;
    if (!ids.includes(parsed.recordId)) ids.push(parsed.recordId);
  }
  return ids;
}

/**
 * Binds interfaces that reference exactly one current artifact to that artifact
 * (the latest interface wins). Interfaces referencing several artifacts or none
 * stay standalone so one view can never hijack unrelated artifact cards.
 */
export function bindArtifactInterfaces(
  records: readonly GeneratedInterfaceRecord[],
  artifacts: readonly { id: string }[],
): ArtifactInterfaceBinding {
  const artifactIds = new Set(artifacts.map((artifact) => artifact.id));
  const byArtifactId = new Map<string, GeneratedInterfaceRecord>();
  const standalone: GeneratedInterfaceRecord[] = [];
  for (const record of records) {
    const ids = artifactDataRefIds(record.descriptor.program);
    if (ids.length === 1 && artifactIds.has(ids[0])) {
      byArtifactId.set(ids[0], record);
    } else {
      standalone.push(record);
    }
  }
  return { byArtifactId, standalone };
}
