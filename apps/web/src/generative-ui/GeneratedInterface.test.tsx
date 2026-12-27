import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { GeneratedInterfaceRecord } from "./types";
import {
  GENERATED_INTERFACE_FALLBACK_TEXT,
  GeneratedInterface,
} from "./GeneratedInterface";

const VALID_PROGRAM =
  'root = Col([title, table])\ntitle = Title("候选分子")\ntable = Table(["名称", "SMILES"], [["候选 A", "CCO"], ["候选 B", "CCN"]])';

function record(
  overrides: Partial<GeneratedInterfaceRecord> = {},
): GeneratedInterfaceRecord {
  return {
    interfaceId: "iface-1",
    toolCallId: "call-1",
    descriptor: {
      schema_version: "sextans.interface.v1",
      kind: "openui_lang",
      library: "@openuidev/intelligent-ui-library",
      library_version: "0.0.7",
      program: VALID_PROGRAM,
    },
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    ...overrides,
  };
}

function descriptorWith(program: string) {
  return { ...record().descriptor, program };
}

describe("GeneratedInterface", () => {
  it("renders a controlled OpenUI table from the interface descriptor", async () => {
    render(<GeneratedInterface record={record()} />);

    expect(await screen.findByText("候选分子")).toBeVisible();
    expect(screen.getByText("候选 A")).toBeVisible();
    expect(screen.getByText("CCO")).toBeVisible();
    expect(screen.getByText("候选 B")).toBeVisible();
    expect(document.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
    expect(screen.queryByText(GENERATED_INTERFACE_FALLBACK_TEXT)).not.toBeInTheDocument();
  });

  it("overrides visible English defaults with Chinese copy", async () => {
    const program = 'root = Col([card])\ncard = Flashcard("正面", "背面")';
    render(<GeneratedInterface record={record({ descriptor: descriptorWith(program) })} />);

    expect(await screen.findByText("正面")).toBeVisible();
    expect(screen.getByText("点击翻转")).toBeVisible();
  });

  it.each([
    ["unknown component", 'root = Col([UnknownWidget("x")])'],
    ["missing required argument", "root = Col([Table([])])"],
    ["invalid argument type", 'root = Col([Table("not-columns", [])])'],
    ["query statement", 'got = Query("search", {})\nroot = Col([Text("x")])'],
    ["non deterministic function", "root = Col([Text(@Random(1, 2))])"],
    ["banned term", 'root = Col([Text("本 Agent 的说明")])'],
    ["oversized program", `root = Col([Text("${"甲".repeat(12000)}")])`],
  ])("degrades %s to plain text instead of a blank or broken interface", (_label, program) => {
    const { container } = render(
      <GeneratedInterface record={record({ descriptor: descriptorWith(program) })} />,
    );

    expect(screen.getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible();
    expect(
      container.querySelector('[data-generated-interface="fallback"]'),
    ).not.toBeNull();
    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("rejects an unsupported envelope version", () => {
    render(
      <GeneratedInterface
        record={record({
          descriptor: { ...record().descriptor, library_version: "9.9.9" },
        })}
      />,
    );
    expect(screen.getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible();
  });

  it("shows a downgrade decision as plain text with its business reason", async () => {
    render(
      <GeneratedInterface
        record={record({ decision: "downgrade", reason: "本轮数据不适合完整渲染，已降级为文字说明" })}
      />,
    );

    expect(screen.getByText("本轮数据不适合完整渲染，已降级为文字说明")).toBeVisible();
    expect(screen.queryByText("候选 A")).not.toBeInTheDocument();
    expect(document.querySelector('[data-generated-interface="openui"]')).toBeNull();
  });

  it.each([
    "LLM 认为这次展示需要降级",
    "分类器返回了降级建议",
    "presentation_classifier downgraded this",
    "openui 渲染失败",
  ])("never shows internal or banned wording from a downgrade reason: %s", (reason) => {
    render(
      <GeneratedInterface record={record({ decision: "downgrade", reason })} />,
    );

    expect(screen.getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible();
    const text = document.body.textContent ?? "";
    expect(text).not.toContain(reason);
    expect(text.toLowerCase()).not.toMatch(
      /\b(agent|skill|llm|mcp|loop|hitl|copilot|a2ui|copilotkit|htmlview)\b/,
    );
    expect(text).not.toContain("presentation_classifier");
  });

  it("never renders internal rule or code fields as visible copy", () => {
    render(
      <GeneratedInterface
        record={record({
          decision: "downgrade",
          reason: "展示内容已降级为文字说明",
          rule: "presentation_classifier",
          code: "PRESENTATION_DOWNGRADE",
        })}
      />,
    );

    expect(screen.getByText("展示内容已降级为文字说明")).toBeVisible();
    const text = document.body.textContent ?? "";
    expect(text).not.toContain("presentation_classifier");
    expect(text).not.toContain("PRESENTATION_DOWNGRADE");
  });

  it("hides denied interfaces entirely", () => {
    const { container } = render(
      <GeneratedInterface record={record({ decision: "deny", reason: "超出范围" })} />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
