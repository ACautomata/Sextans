import { describe, expect, it } from "vitest";
import { detectInlineFreeViewData } from "./free-view/inline-data";
import {
  ARTIFACT_CONTROLLED_EXAMPLE_PROGRAM,
  FREE_VIEW_3D_EXAMPLE_HTML,
  FREE_VIEW_3D_EXAMPLE_PROGRAM,
  PROMPT_VERSION,
  QUERY_RECORD_EXAMPLE_PROGRAM,
} from "./prompt";
import { buildLibrarySystemPrompt } from "./prompt";
import { validateProgram } from "./validate";

describe("3D molecular prompt example", () => {
  it("is a valid free view that reads conformer data without inline geometry", () => {
    expect(validateProgram(FREE_VIEW_3D_EXAMPLE_PROGRAM).ok).toBe(true);
    expect(detectInlineFreeViewData(FREE_VIEW_3D_EXAMPLE_HTML)).toBeNull();
    expect(FREE_VIEW_3D_EXAMPLE_HTML).toContain("https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js");
    expect(FREE_VIEW_3D_EXAMPLE_HTML).toContain("window.__SEXTANS_DATA__");
    expect(FREE_VIEW_3D_EXAMPLE_HTML).toContain("conformer");
    expect(FREE_VIEW_3D_EXAMPLE_PROGRAM).toContain("query_record:");
  });
});


describe("controlled query record prompt example", () => {
  it("is a valid controlled program with no free view and Chinese citations", () => {
    expect(validateProgram(QUERY_RECORD_EXAMPLE_PROGRAM).ok).toBe(true);
    expect(QUERY_RECORD_EXAMPLE_PROGRAM).not.toContain("HtmlView");
    expect(QUERY_RECORD_EXAMPLE_PROGRAM).toContain("Table(");
    expect(QUERY_RECORD_EXAMPLE_PROGRAM).toContain("Quote(");
  });
});

describe("controlled artifact prompt routing", () => {
  it("provides a valid controlled artifact example without free view or dataRef", () => {
    expect(validateProgram(ARTIFACT_CONTROLLED_EXAMPLE_PROGRAM).ok).toBe(true);
    expect(ARTIFACT_CONTROLLED_EXAMPLE_PROGRAM).not.toContain("HtmlView");
    expect(ARTIFACT_CONTROLLED_EXAMPLE_PROGRAM).not.toContain("dataRef");
    expect(ARTIFACT_CONTROLLED_EXAMPLE_PROGRAM).toContain("Table(");
  });

  it("routes candidate molecules, formulations and plans to controlled components with sources", () => {
    const prompt = buildLibrarySystemPrompt();
    expect(prompt).toContain("候选分子");
    expect(prompt).toContain("候选配方");
    expect(prompt).toContain("实验方案");
    expect(prompt).toContain("配比");
    expect(prompt).toContain("工艺参数");
    expect(prompt).toContain("物料清单");
    expect(prompt).toContain("source_tool_call_ids");
    expect(prompt).not.toContain("artifact:");
    expect(prompt).not.toContain("不能由受控组件转写");
    expect(prompt).not.toContain("产物中的数值、SMILES、结构、配比或文献依据仍不得写入受控组件参数");
    expect(PROMPT_VERSION).not.toBe("sextans-openui-prompt-2026-12-28.v9");
  });
});
