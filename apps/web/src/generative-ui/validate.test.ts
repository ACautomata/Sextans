import { describe, expect, it } from "vitest";
import { validateDescriptor, validateInterface, validateProgram } from "./validate";
import { validateLegacyInterface, validateLegacyProgram } from "./legacy/validate";

const VALID_PROGRAM =
  'root = Col([title, table])\ntitle = Title("候选分子")\ntable = Table(["名称", "SMILES"], [["候选 A", "CCO"]])';

function baseDescriptor(program: string) {
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program,
  };
}

function htmlViewProgram(html: string, dataRef: string): string {
  return `root = Col([view])\nview = HtmlView(${JSON.stringify(html)}, ${JSON.stringify(dataRef)})`;
}

describe("validateProgram", () => {
  it("accepts a controlled program with Chinese content", () => {
    const result = validateProgram(VALID_PROGRAM);
    expect(result.ok).toBe(true);
  });

  it.each([
    "A2UI",
    "Open Generative UI",
    "CopilotKit",
    "HtmlView",
    "Agent",
    "Skill",
    "LLM",
    "MCP",
    "Loop",
    "HITL",
    "Copilot",
  ])("rejects the banned term %s in visible text", (term) => {
    const result = validateProgram(`root = Col([Text("前缀 ${term} 后缀")])`);
    expect(result).toMatchObject({ ok: false, code: "banned_term" });
  });

  it("accepts builtin functions and allowed actions", () => {
    const program =
      'root = Col([summary, button])\nsummary = Text("共 " + @Count([1, 2]) + " 项")\nbutton = Button("继续提问", @ToAssistant("展开第二项"))';
    expect(validateProgram(program).ok).toBe(true);
  });

  it("accepts @OpenUrl programs but leaves the action to the host to ignore", () => {
    const program =
      'root = Col([button])\nbutton = Button("打开文档", @OpenUrl("https://example.com"))';
    expect(validateProgram(program).ok).toBe(true);
  });

  it.each([
    ["free view without dataRef", 'root = Col([view])\nview = HtmlView("<p>x</p>")'],
    ["free view with dataRef and pinned URL", 'root = Col([view])\nview = HtmlView("<script src=\\"https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js\\"></script>", "query_record:q1", 320, "分子视图")'],
    ["dataRef call", 'root = Col([Text(dataRef("query_record:q1"))])'],
    ["host data global read", 'root = Col([Text(window.__SEXTANS_DATA__)])'],
  ])("rejects retired free view or dataRef syntax on the new path: %s", (_label, program) => {
    const result = validateProgram(program);
    expect(result).toMatchObject({ ok: false, code: "free_view_forbidden" });
    expect(validateInterface({ ...baseDescriptor(program), program })).toMatchObject({
      ok: false,
      code: "free_view_forbidden",
    });
  });

  it.each([
    ["missing dataRef", 'root = Col([view])\nview = HtmlView("<p>x</p>")', "missing_data_ref"],
    ["empty dataRef", 'root = Col([view])\nview = HtmlView("<p>x</p>", "")', "missing_data_ref"],
    ["empty dataRef array", 'root = Col([view])\nview = HtmlView("<p>x</p>", [])', "missing_data_ref"],
    ["non-pinned external URL", 'root = Col([view])\nview = HtmlView("<script src=\\"https://evil.example/x.js\\"></script>", "query_record:q1")', "free_view_url"],
    ["pinned URL with query", 'root = Col([view])\nview = HtmlView("<script src=\\"https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js?x=1\\"></script>", "query_record:q1")', "free_view_url"],
    ["pinned URL with fragment", 'root = Col([view])\nview = HtmlView("<link rel=\\"stylesheet\\" href=\\"https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js#frag\\">", "query_record:q1")', "free_view_url"],
    ["malformed dataRef", htmlViewProgram("<p>x</p>", "q1"), "invalid_data_ref"],
    ["unknown dataRef kind", htmlViewProgram("<p>x</p>", "table:q1"), "invalid_data_ref"],
    ["inline coordinates", htmlViewProgram("<script>var c=[[1.234,2.345,3.456],[4.567,5.678,6.789]];</script>", "query_record:q1"), "inline_data"],
    ["inline numeric array", htmlViewProgram("<script>var ys=[1.2, 3.4, 5.6, 7.8];</script>", "query_record:q1"), "inline_data"],
    ["inline SMILES", htmlViewProgram("<script>var s=\"c1ccccc1\";</script>", "query_record:q1"), "inline_data"],
    ["inline scientific value", htmlViewProgram("<table><tr><td>-6.812</td></tr></table>", "query_record:q1"), "inline_data"],
    ["inline fabricated atom literals", htmlViewProgram('<script>var atoms=[["C",0,0,0],["O",1,0,0]];</script>', "query_record:q1"), "inline_data"],
    ["inline geometry buffer", htmlViewProgram("<script>var p=new Float32Array([0,0,0,1.4,0,0.5,0,1,0]);</script>", "query_record:q1"), "inline_data"],
    [
      "inline SMILES-derived geometry",
      htmlViewProgram(
        '<script>var s=window.__SEXTANS_DATA__.records[0].data.output.results[0].smiles;var v=$3Dmol.createViewer("viewer");v.addModel(s,"smi");</script>',
        "query_record:q1",
      ),
      "inline_data",
    ],
  ])("legacy archive validation still enforces legacy free-view rule for %s", (_label, program, code) => {
    const result = validateLegacyProgram(program);
    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.code).toBe(code);
  });

  it("legacy archive validation accepts free view dataRef programs and extracts refs", () => {
    const program = htmlViewProgram(
      '<div id="chart"></div><script src="https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js"></script>',
      "query_record:q1",
    );
    expect(validateLegacyProgram(program).ok).toBe(true);
    const multi = validateLegacyProgram(
      `root = Col([view])\nview = HtmlView("<p>x</p>", ["hot_note:s1", "team_board:s1"])`,
    );
    expect(multi.ok && multi.dataRefs).toEqual(["hot_note:s1", "team_board:s1"]);
  });

  it.each([
    ["unknown component", 'root = Col([UnknownWidget("x")])', "unknown_component"],
    [
      "unsupported Action multi-step button",
      'root = Col([Button("继续提问", Action([@ToAssistant("A"), @ToAssistant("B")]))])',
      "unknown_component",
    ],
    ["missing required argument", "root = Col([Table([])])", "parse_error"],
    ["wrong argument type", 'root = Col([Table("not-columns", [])])', "parse_error"],
    ["query statement", 'got = Query("search", {})\nroot = Col([Text("x")])', "statement_forbidden"],
    ["mutation statement", 'saved = Mutation("save", {})\nroot = Col([Text("x")])', "statement_forbidden"],
    ["non deterministic function", "root = Col([Text(@Random(1, 2))])", "non_deterministic"],
    ["disallowed action", 'root = Col([Button("运行", @Run("save"))])', "action_forbidden"],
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

  it("defaults the surface to message and accepts detail surfaces", () => {
    const defaulted = validateDescriptor(descriptor);
    expect(defaulted.ok).toBe(true);
    if (defaulted.ok) expect(defaulted.descriptor.surface).toBe("message");
    for (const surface of [
      "hot_note",
      "memory_index",
      "activity_timeline",
      "team_board",
      "review_detail",
      "validation_detail",
    ]) {
      const accepted = validateDescriptor({ ...descriptor, surface });
      expect(accepted.ok).toBe(true);
      if (accepted.ok) expect(accepted.descriptor.surface).toBe(surface);
    }
  });

  it.each([
    ["unknown surface", { ...descriptor, surface: "sidebar" }],
    ["non-string surface", { ...descriptor, surface: 42 }],
  ])("rejects %s", (_label, value) => {
    const result = validateDescriptor(value);
    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.code).toBe("envelope_invalid");
  });

  it("reports normalized free-view data refs for legacy surface binding only", () => {
    const result = validateLegacyInterface({
      ...descriptor,
      program: htmlViewProgram("<p>x</p>", "hot_note:s1"),
    });
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.dataRefs).toEqual(["hot_note:s1"]);

    const live = validateInterface({
      ...descriptor,
      program: htmlViewProgram("<p>x</p>", "hot_note:s1"),
    });
    expect(live).toMatchObject({ ok: false, code: "free_view_forbidden" });

    const multiple = validateLegacyInterface({
      ...descriptor,
      program: `root = Col([view])\nview = HtmlView("<p>x</p>", ["hot_note:s1", "team_board:s1"])`,
    });
    expect(multiple.ok).toBe(true);
    if (multiple.ok) expect(multiple.dataRefs).toEqual(["hot_note:s1", "team_board:s1"]);

    const controlled = validateInterface(descriptor);
    expect(controlled.ok).toBe(true);
    if (controlled.ok) expect(controlled.dataRefs).toEqual([]);
  });
});


describe("validateDescriptor source annotation", () => {
  it("preserves source_tool_call_ids and defaults absent annotation to empty list", () => {
    const withIds = validateDescriptor({
      ...JSON.parse(JSON.stringify({
        schema_version: "sextans.interface.v1",
        kind: "openui_lang",
        library: "@openuidev/intelligent-ui-library",
        library_version: "0.0.7",
        program: VALID_PROGRAM,
      })),
      source_tool_call_ids: ["call-q1"],
    });
    expect(withIds.ok).toBe(true);
    if (withIds.ok) expect(withIds.descriptor.source_tool_call_ids).toEqual(["call-q1"]);

    const legacy = validateDescriptor({
      schema_version: "sextans.interface.v1",
      kind: "openui_lang",
      library: "@openuidev/intelligent-ui-library",
      library_version: "0.0.7",
      program: VALID_PROGRAM,
    });
    expect(legacy.ok).toBe(true);
    if (legacy.ok) expect(legacy.descriptor.source_tool_call_ids ?? []).toEqual([]);
  });

  it("rejects malformed source_tool_call_ids envelopes", () => {
    for (const bad of ["call-q1", ["call-q1", 5], [""]]) {
      const result = validateDescriptor({
        schema_version: "sextans.interface.v1",
        kind: "openui_lang",
        library: "@openuidev/intelligent-ui-library",
        library_version: "0.0.7",
        program: VALID_PROGRAM,
        source_tool_call_ids: bad,
      });
      expect(result.ok).toBe(false);
    }
  });
});
