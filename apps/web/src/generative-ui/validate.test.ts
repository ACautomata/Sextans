import { describe, expect, it } from "vitest";
import { validateDescriptor, validateInterface, validateProgram } from "./validate";

const VALID_PROGRAM =
  'root = Col([title, table])\ntitle = Title("候选分子")\ntable = Table(["名称", "SMILES"], [["候选 A", "CCO"]])';

describe("validateProgram", () => {
  it("accepts a controlled program with Chinese content", () => {
    const result = validateProgram(VALID_PROGRAM);
    expect(result.ok).toBe(true);
  });

  it("accepts builtin functions and allowed actions", () => {
    const program =
      'root = Col([summary, button])\nsummary = Text("共 " + @Count([1, 2]) + " 项")\nbutton = Button("继续提问", @ToAssistant("展开第二项"))';
    expect(validateProgram(program).ok).toBe(true);
  });

  it.each([
    ["unknown component", 'root = Col([UnknownWidget("x")])', "unknown_component"],
    ["missing required argument", "root = Col([Table([])])", "parse_error"],
    ["wrong argument type", 'root = Col([Table("not-columns", [])])', "parse_error"],
    ["query statement", 'got = Query("search", {})\nroot = Col([Text("x")])', "statement_forbidden"],
    ["mutation statement", 'saved = Mutation("save", {})\nroot = Col([Text("x")])', "statement_forbidden"],
    ["non deterministic function", "root = Col([Text(@Random(1, 2))])", "non_deterministic"],
    ["disallowed action", 'root = Col([Button("打开", @OpenUrl("https://example.com"))])', "action_forbidden"],
    ["unknown function", "root = Col([Text(@NoSuchFn(1))])", "unknown_function"],
    ["banned term", 'root = Col([Text("本 Agent 的说明")])', "banned_term"],
    ["missing root", 'hello = Col([Text("x")])', "no_root"],
    ["orphaned statement", 'root = Col([Text("x")])\nextra = Text("y")', "orphaned"],
    ["program too large", `root = Col([Text("${"甲".repeat(12000)}")])`, "program_too_large"],
  ])("rejects %s", (_label, program, code) => {
    const result = validateProgram(program);
    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.code).toBe(code);
  });
});

describe("validateDescriptor", () => {
  const descriptor = {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program: VALID_PROGRAM,
  };

  it("accepts the versioned envelope", () => {
    expect(validateDescriptor(descriptor).ok).toBe(true);
  });

  it.each([
    ["not an object", "x", "envelope_invalid"],
    ["missing program", { ...descriptor, program: undefined }, "envelope_invalid"],
    ["empty program", { ...descriptor, program: "" }, "envelope_invalid"],
    ["wrong schema version", { ...descriptor, schema_version: "sextans.interface.v0" }, "unsupported_version"],
    ["wrong library version", { ...descriptor, library_version: "9.9.9" }, "unsupported_version"],
    ["wrong kind", { ...descriptor, kind: "html" }, "unsupported_version"],
    ["oversized program", { ...descriptor, program: "x".repeat(12001) }, "program_too_large"],
  ])("rejects %s", (_label, value, code) => {
    const result = validateDescriptor(value);
    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.code).toBe(code);
  });

  it("validates the combined interface", () => {
    expect(validateInterface({ ...descriptor, program: 'root = Col([Nope("x")])' }).ok).toBe(false);
    expect(validateInterface(descriptor).ok).toBe(true);
  });
});
