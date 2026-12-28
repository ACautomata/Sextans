import { describe, expect, it } from "vitest";
import { detectInlineFreeViewData } from "./free-view/inline-data";
import { FREE_VIEW_3D_EXAMPLE_HTML, FREE_VIEW_3D_EXAMPLE_PROGRAM, QUERY_RECORD_EXAMPLE_PROGRAM } from "./prompt";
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
