import { describe, expect, it } from "vitest";
import { buildOpenUiArtifacts } from "./artifacts";
import { BANNED_TERMS, BUILTIN_FUNCTIONS, DEFAULT_PROP_OVERRIDES } from "./library";
import { buildPromptOptions } from "./prompt";

const CJK = /[\u4e00-\u9fff]/;

function escaped(term: string): string {
  return term
    .split(/\s+/)
    .map((part) => part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))
    .join("\\s+");
}

function bannedMatches(text: string): string[] {
  return BANNED_TERMS.filter((term) =>
    new RegExp(`(?<![A-Za-z0-9_])${escaped(term)}(?![A-Za-z0-9_])`, "i").test(text),
  );
}

/** Component syntax remains `HtmlView(`, but prose must say 「自由视图」. */
function withoutComponentSyntax(text: string): string {
  return text.replace(/HtmlView(?=\s*\()/g, "【自由视图组件】");
}

interface SpecDocument {
  banned_terms: string[];
  localized_defaults: Record<string, Record<string, string>>;
  components: string[];
  functions: string[];
  builtin_functions: string[];
  spec: {
    components: Record<string, { description?: string }>;
    functions: Record<string, { description?: string }>;
    componentGroups?: Array<{ name: string; components: string[]; notes?: string[] }>;
  };
}

describe("generated interface terminology", () => {
  it("keeps the forbidden-term list aligned with the glossary and ADR", () => {
    expect([...BANNED_TERMS]).toEqual([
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
    ]);
  });

  it("localizes every component description, function description and group note", () => {
    const spec = JSON.parse(buildOpenUiArtifacts().specJson) as SpecDocument;
    for (const [name, component] of Object.entries(spec.spec.components)) {
      const description = component.description ?? "";
      expect(description, `component ${name}`).toMatch(CJK);
      expect(bannedMatches(description), `component ${name}`).toEqual([]);
    }
    for (const [name, fn] of Object.entries(spec.spec.functions)) {
      const description = fn.description ?? "";
      expect(description, `function ${name}`).toMatch(CJK);
      expect(bannedMatches(description), `function ${name}`).toEqual([]);
    }
    const groups = spec.spec.componentGroups ?? [];
    expect(groups.length).toBeGreaterThan(0);
    for (const group of groups) {
      expect(group.name, "group name").toMatch(CJK);
      expect(bannedMatches(group.name), "group name").toEqual([]);
      for (const note of group.notes ?? []) {
        expect(note, `group ${group.name} note`).toMatch(CJK);
        expect(bannedMatches(note), `group ${group.name} note`).toEqual([]);
      }
    }
    for (const [component, defaults] of Object.entries(DEFAULT_PROP_OVERRIDES)) {
      for (const [field, value] of Object.entries(defaults)) {
        const text = String(value);
        expect(text, `${component}.${field}`).toMatch(CJK);
        expect(bannedMatches(text), `${component}.${field}`).toEqual([]);
      }
    }
    expect(spec.localized_defaults).toEqual(DEFAULT_PROP_OVERRIDES);
  });

  it("uses Chinese for the generated prompt prose and built-in function descriptions", () => {
    const { promptText } = buildOpenUiArtifacts();
    const stripped = withoutComponentSyntax(promptText);
    expect(bannedMatches(stripped)).toEqual([]);
    for (const heading of [
      "## 语法规则",
      "## 组件签名",
      "## 内置函数",
      "## 动作",
      "## 变量提升与流式输出",
      "## 示例",
      "## 重要规则",
      "## 最终检查",
    ]) {
      expect(promptText).toContain(heading);
    }
    for (const name of BUILTIN_FUNCTIONS) {
      const line = promptText.split("\n").find((candidate) => candidate.startsWith(`@${name}(`));
      expect(line, `builtin ${name}`).toBeDefined();
      const description = (line ?? "").split(" — ").slice(1).join(" — ");
      expect(description, `builtin ${name}`).toMatch(CJK);
      expect(bannedMatches(description), `builtin ${name}`).toEqual([]);
    }
    const upstreamEnglish = [
      "## Syntax Rules",
      "## Component Signatures",
      "## Built-in Functions",
      "## Action — Button Behavior",
      "## Hoisting & Streaming",
      "## Important Rules",
      "## Final Verification",
      "Example — simple nav",
      "Tap to flip",
      "Choose…",
      "Compose the answer like a page",
      "Use Image only with a URL",
      "Answer with a working tool whenever",
      "@Random, @Pick and @Shuffle",
    ];
    for (const phrase of upstreamEnglish) {
      expect(promptText, phrase).not.toContain(phrase);
    }
  });

  it("does not put forbidden terms into the prompt rules themselves", () => {
    const options = buildPromptOptions();
    for (const rule of options.additionalRules ?? []) {
      expect(rule, rule.slice(0, 24)).toMatch(CJK);
      expect(bannedMatches(rule), rule.slice(0, 24)).toEqual([]);
    }
    for (const example of options.examples ?? []) {
      expect(bannedMatches(withoutComponentSyntax(example)), example.slice(0, 24)).toEqual([]);
    }
  });

  it("keeps only the free-view component syntax when mentioning HtmlView", () => {
    const { promptText } = buildOpenUiArtifacts();
    const withoutSyntax = withoutComponentSyntax(promptText);
    expect(withoutSyntax).not.toMatch(/htmlview/i);
    expect(promptText).toContain("HtmlView(");
    for (const line of promptText.split("\n")) {
      if (/htmlview/i.test(line)) {
        expect(line, line.slice(0, 80)).toMatch(/HtmlView\s*\(/);
      }
    }
  });
});
