import { createParser } from "@openuidev/react-lang";
import { describe, expect, it } from "vitest";
import { loadConformerSamples } from "../test/conformer-fixture";
import { detectInlineFreeViewData } from "./free-view/inline-data";
import { generativeLibrary } from "./library";
import {
  ARTIFACT_CONTROLLED_EXAMPLE_PROGRAM,
  buildLibrarySystemPrompt,
  FREE_VIEW_3D_EXAMPLE_HTML,
  FREE_VIEW_3D_EXAMPLE_PROGRAM,
  MOLECULE_3D_EXAMPLE_PROGRAM,
  PROMPT_VERSION,
  QUERY_RECORD_EXAMPLE_PROGRAM,
} from "./prompt";
import { validateProgram } from "./validate";

describe("3D molecular prompt example (legacy archive replay)", () => {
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

describe("controlled 3D molecular prompt example", () => {
  it("transcribes the real fixture conformer into Molecule3D without free view or dataRef", () => {
    const result = validateProgram(MOLECULE_3D_EXAMPLE_PROGRAM);
    expect(result.ok).toBe(true);
    expect(MOLECULE_3D_EXAMPLE_PROGRAM).toContain("Molecule3D(");
    expect(MOLECULE_3D_EXAMPLE_PROGRAM).not.toContain("HtmlView");
    expect(MOLECULE_3D_EXAMPLE_PROGRAM).not.toContain("dataRef");
    expect(MOLECULE_3D_EXAMPLE_PROGRAM).not.toContain("window.__SEXTANS_DATA__");

    const parser = createParser(generativeLibrary.toJSONSchema(), generativeLibrary.root);
    const parsed = parser.parse(MOLECULE_3D_EXAMPLE_PROGRAM);
    expect(parsed.meta?.errors ?? []).toHaveLength(0);
    const children = (parsed.root?.props?.children ?? []) as Array<{
      typeName: string;
      props: Record<string, unknown>;
    }>;
    const view = children.find((child) => child.typeName === "Molecule3D");
    expect(view).toBeDefined();
    const ethanol = loadConformerSamples().ethanol.results[0].conformer!;
    expect(view?.props.atoms).toEqual(ethanol.atoms);
    expect(view?.props.bonds).toEqual(ethanol.bonds);
  });
});
