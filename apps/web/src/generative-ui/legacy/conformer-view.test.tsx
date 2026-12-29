import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { loadConformerSamples } from "../../test/conformer-fixture";
import { HardenedHtmlView } from "./HtmlView";
import { detectInlineFreeViewData } from "./inline-data";
import { PINNED_LIBRARY_URLS } from "./policy";
import { FREE_VIEW_3D_EXAMPLE_HTML, FREE_VIEW_3D_EXAMPLE_PROGRAM } from "./fixture";
import { validateLegacyProgram } from "./validate";

function injectedConformerData(sample: ReturnType<typeof loadConformerSamples>["ethanol"]) {
  return {
    refs: ["query_record:call-3d"],
    records: [
      {
        ref: "query_record:call-3d",
        kind: "query_record",
        id: "call-3d",
        data: {
          tool_call_id: "call-3d",
          tool_name: "compute_properties",
          service: "properties",
          output: sample,
        },
      },
    ],
  };
}

describe("3D molecular free view with real conformer data", () => {
  it("renders the authoritative conformer through 3Dmol with pinned URL and SRI", () => {
    const { ethanol } = loadConformerSamples();
    const conformer = ethanol.results[0].conformer;
    expect(conformer).not.toBeNull();
    expect(validateLegacyProgram(FREE_VIEW_3D_EXAMPLE_PROGRAM).ok).toBe(true);
    expect(detectInlineFreeViewData(FREE_VIEW_3D_EXAMPLE_HTML)).toBeNull();
    const { container } = render(
      <HardenedHtmlView
        html={FREE_VIEW_3D_EXAMPLE_HTML}
        height={420}
        title="3D 分子视图"
        pending={false}
        data={injectedConformerData(ethanol)}
      />,
    );
    const frame = container.querySelector("iframe");
    expect(frame).not.toBeNull();
    expect(frame?.getAttribute("sandbox")).toBe("allow-scripts");
    expect(frame?.getAttribute("sandbox")).not.toContain("allow-same-origin");
    const srcDoc = frame?.getAttribute("srcdoc") ?? "";

    expect(srcDoc).toContain("default-src 'none'");
    expect(srcDoc).toContain("connect-src 'none'");
    expect(srcDoc).toContain("trusted-types sextans-free-view");
    for (const asset of PINNED_LIBRARY_URLS) {
      expect(srcDoc).toContain(asset.url);
    }
    expect(srcDoc).toContain(
      "<script src='https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js' integrity=\"sha384-zxWwO8usW1MzUHquSL3foT+Cw2ndelPQ5bNzHVYdKGiJ0vqvqQ8Y9XeKLmotffmQ\" crossorigin=\"anonymous\"></script>",
    );
    expect(srcDoc).toContain("window.__SEXTANS_DATA__=");
    expect(srcDoc).toContain('"tool_call_id":"call-3d"');
    expect(srcDoc).toContain('"method":"rdkit-etkdg-v3-mmff94"');
    expect(srcDoc).toContain('"seed":98859589');
    expect(srcDoc).toContain('"units":"angstrom"');
    for (const atom of conformer!.atoms.slice(0, 3)) {
      expect(srcDoc).toContain(`"x":${atom.x}`);
    }

    const modelHtmlStart = srcDoc.lastIndexOf("<div id='viewer'");
    expect(modelHtmlStart).toBeGreaterThan(-1);
    const modelHtml = srcDoc.slice(modelHtmlStart);
    expect(modelHtml).toContain("window.__SEXTANS_DATA__");
    expect(modelHtml).toContain("conformer.atoms");
    expect(modelHtml).toContain("addModel");
    for (const atom of conformer!.atoms) {
      expect(modelHtml).not.toContain(String(atom.x));
      expect(modelHtml).not.toContain(String(atom.y));
      expect(modelHtml).not.toContain(String(atom.z));
    }
    expect(modelHtml).not.toContain("CCO");
    expect(modelHtml).not.toContain("C9H8O4");
  });

  it("also carries the real aspirin conformer with 21 atoms and 21 bonds", () => {
    const { aspirin } = loadConformerSamples();
    const conformer = aspirin.results[0].conformer;
    expect(conformer?.atoms).toHaveLength(21);
    expect(conformer?.bonds).toHaveLength(21);
    expect(aspirin.results[0].molecular_formula).toBe("C9H8O4");
    const { container } = render(
      <HardenedHtmlView
        html={FREE_VIEW_3D_EXAMPLE_HTML}
        pending={false}
        data={injectedConformerData(aspirin)}
      />,
    );
    const srcDoc = container.querySelector("iframe")?.getAttribute("srcdoc") ?? "";
    expect(srcDoc).toContain('"molecular_formula":"C9H8O4"');
    expect(srcDoc).toContain('"x":');
    const modelHtmlStart = srcDoc.lastIndexOf("<div id='viewer'");
    const modelHtml = srcDoc.slice(modelHtmlStart);
    for (const atom of conformer!.atoms) {
      expect(modelHtml).not.toContain(String(atom.x));
    }
  });
});
