// Shared scanning helpers for OpenUI program source and parsed element trees.
// Both the validator and the interface binders inspect programs before/after
// parsing; keeping the scanner in one place keeps their literal and element
// traversal consistent.
import type { ElementNode } from "@openuidev/react-lang";
import { FREE_VIEW_COMPONENT } from "./free-view/policy";

export interface ProgramSourceParts {
  /** Program text with string literal bodies blanked out. */
  code: string;
  /** Decoded string literal bodies in source order. */
  literals: string[];
}

export function splitProgram(source: string): ProgramSourceParts {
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

export function walkElementNodes(
  node: unknown,
  visit: (element: ElementNode) => void,
): void {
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

/**
 * Extracts literal dataRef argument values passed to free-view components.
 * Works on invalid programs too, so a failed interface still degrades in place
 * at the record/artifact its literal dataRef points to.
 */
export function freeViewLiteralDataRefs(program: string): string[] {
  const tokens = tokenize(program);
  const refs: string[] = [];
  for (let index = 0; index < tokens.length - 1; index += 1) {
    const token = tokens[index];
    const next = tokens[index + 1];
    if (token.kind !== "ident" || token.value !== FREE_VIEW_COMPONENT) continue;
    if (next.kind !== "punct" || next.value !== "(") continue;
    const args = splitCallArguments(tokens, index + 1);
    if (args.length < 2) continue;
    refs.push(...literalRefs(args[1]));
  }
  return refs;
}
