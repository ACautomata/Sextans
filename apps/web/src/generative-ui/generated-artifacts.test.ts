import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { buildOpenUiArtifacts } from "./artifacts";

const REPO_ROOT = resolve(process.cwd(), "../..");

function committed(path: string): string {
  return readFileSync(resolve(REPO_ROOT, path), "utf-8");
}

describe("generated OpenUI artifacts", () => {
  it("match the adapter library, whitelist and Chinese prompt", () => {
    const fresh = buildOpenUiArtifacts();
    expect(committed("apps/web/src/generative-ui/generated/openui-spec.json")).toBe(
      fresh.specJson,
    );
    expect(committed("apps/web/src/generative-ui/generated/system-prompt.zh.txt")).toBe(
      fresh.promptText,
    );
    expect(
      committed("services/agent-runtime/runtime/app/presentation/generated/openui-library.json"),
    ).toBe(fresh.runtimeLibraryJson);
    expect(
      committed(
        "services/agent-runtime/runtime/app/presentation/generated/system-prompt.zh.txt",
      ),
    ).toBe(fresh.promptText);
  });

  it("does not advertise unsupported multi-step Action buttons", () => {
    expect(buildOpenUiArtifacts().promptText).not.toContain("Action([");
  });

  it("keeps the spec, whitelist and prompt on the pinned versions", () => {
    const fresh = buildOpenUiArtifacts();
    expect(fresh.promptText).toContain("界面描述");
    expect(fresh.promptText).toContain("Table(");
    const spec = JSON.parse(fresh.specJson) as {
      library: string;
      library_version: string;
      react_lang_version: string;
      lang_core_version: string;
      components: string[];
      functions: string[];
      allowed_actions: string[];
      removed_components: string[];
      non_deterministic_functions: string[];
      interface: {
        schema_version: string;
        program_max_chars: number;
        program_downgrade_chars: number;
      };
      free_view: {
        component: string;
        min_height: number;
        max_height: number;
        policy_name: string;
        csp: string;
        pinned_urls: Array<{ host: string; url: string; integrity: string }>;
        data_ref_kinds: string[];
        data_ref_max_items: number;
        data_ref_max_chars: number;
        data_ref_max_id_chars: number;
      };
    };
    expect(spec.library).toBe("@openuidev/intelligent-ui-library");
    expect(spec.library_version).toBe("0.0.7");
    expect(spec.react_lang_version).toBe("1.4.2");
    expect(spec.lang_core_version).toBe("1.4.2");
    expect(spec.interface.schema_version).toBe("sextans.interface.v1");
    expect(spec.interface.program_max_chars).toBe(12000);
    expect(spec.interface.program_downgrade_chars).toBe(8000);
    expect(spec.components).toContain("HtmlView");
    expect(spec.removed_components).toEqual([]);
    expect(spec.functions).not.toContain("Random");
    expect(spec.non_deterministic_functions).toEqual([
      "Now",
      "Pick",
      "Random",
      "Shuffle",
      "Today",
    ]);
    expect(spec.allowed_actions).toContain("ToAssistant");
    expect(spec.allowed_actions).toContain("OpenUrl");
    expect(spec.free_view.component).toBe("HtmlView");
    expect(spec.free_view.min_height).toBe(80);
    expect(spec.free_view.max_height).toBe(2400);
    expect(spec.free_view.policy_name).toBe("sextans-free-view");
    expect(spec.free_view.csp).toContain("connect-src 'none'");
    expect(spec.free_view.pinned_urls.length).toBeGreaterThanOrEqual(4);
    expect(spec.free_view.data_ref_kinds).toEqual([
      "query_record",
      "artifact",
      "hot_note",
      "team_board",
      "memory_index",
      "activity_timeline",
      "review_record",
      "validation_report",
    ]);
    expect(spec.free_view.data_ref_max_items).toBe(8);
    expect(spec.free_view.data_ref_max_chars).toBe(256);
    expect(spec.free_view.data_ref_max_id_chars).toBe(200);
    expect(fresh.promptText).toContain("dataRef");
    expect(fresh.promptText).toContain("HtmlView(");
    expect(fresh.promptText).not.toContain("artifact:");
    expect(fresh.promptText).toContain("候选配方");
    expect(fresh.promptText).toContain("实验方案");
    expect(fresh.promptText).toContain("物料清单");
    expect(fresh.promptText).toContain("source_tool_call_ids");
  });

  it("guides 3D molecular views to controlled Molecule3D with transcribed conformer and source annotation", () => {
    const fresh = buildOpenUiArtifacts();
    const prompt = fresh.promptText;
    expect(prompt).toContain("Molecule3D(");
    expect(prompt).toContain("三维分子视图");
    expect(prompt).toContain("include_conformer");
    expect(prompt).toContain("conformer");
    expect(prompt).toContain("atoms");
    expect(prompt).toContain("bonds");
    expect(prompt).toContain("conformer_error");
    expect(prompt).toContain("source_tool_call_ids");
    expect(prompt).toContain("不得由结构文本推导");
    expect(prompt).toContain("暂无可用的权威构象数据");
    expect(prompt).not.toContain("三维分子视图按下方三维视图规则使用自由视图");
    expect(prompt).not.toContain("3D 分子视图：使用自由视图");
    expect(prompt).not.toContain("3D 分子视图：dataRef 指向包含权威构象");
  });
});
