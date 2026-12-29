import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { capabilityLabel, queryLabel, queryOutcomeLabel, serviceLabel } from "../domain";
import type { ReviewRecord } from "../stream";
import { mcpServerForTool, toolLabel } from "../toolNames";
import { QueryRecord } from "./message-elements";
import { QueryRecordCard } from "./QueryRecordCard";

afterEach(() => {
  cleanup();
});

const FORBIDDEN_TOKENS = [
  "MCP",
  "numerics",
  "planning",
  "sandbox-bash",
  "solve_model",
  "Bash",
  "Agent",
  "Skill",
  "LLM",
  "ToolCall",
  "HITL",
];

function expectPureChineseLabel(text: string): void {
  for (const token of FORBIDDEN_TOKENS) {
    expect(text).not.toContain(token);
  }
}

function draftRecord(overrides: Partial<ReviewRecord> = {}): ReviewRecord {
  return {
    toolCallId: "tc-bash-1",
    toolName: "Bash",
    mcpServer: "sandbox-bash",
    input: { command: "python3 step1.py" },
    decision: "allow",
    reason: "符合当前已启用能力与参数要求",
    rule: "deterministic_rules",
    reviewMode: "auto",
    status: "success",
    durationMs: 42,
    output: {
      ok: true,
      kind: "draft_smoke",
      exploratory: true,
      background: false,
      timed_out: false,
      exit_code: 0,
      stdout: "42\n",
      stderr: "",
      summary: "草稿试跑已完成，结果仅供探索参考",
    },
    ...overrides,
  } as ReviewRecord;
}

describe("Bash draft smoke labels and exploratory badge", () => {
  it("maps tool, query, service and capability labels to pure Chinese", () => {
    expect(toolLabel("Bash")).toBe("草稿试跑");
    expect(mcpServerForTool("Bash")).toBe("sandbox-bash");
    expect(queryLabel("Bash")).toBe("草稿试跑");
    expect(serviceLabel("sandbox-bash")).toBe("代码沙箱");
    expect(capabilityLabel("numerical_modeling")).toBe("数值建模与实验规划");
    for (const text of [
      toolLabel("Bash"),
      queryLabel("Bash"),
      serviceLabel("sandbox-bash"),
      capabilityLabel("numerical_modeling"),
    ]) {
      expectPureChineseLabel(text);
    }
  });

  it("labels draft outcomes as exploratory instead of formal validation", () => {
    const normal = queryOutcomeLabel(draftRecord().output) ?? "";
    expect(normal).toContain("探索");
    expect(normal).not.toContain("未核验");
    expectPureChineseLabel(normal);

    const timedOut = queryOutcomeLabel({
      kind: "draft_smoke",
      exploratory: true,
      timed_out: true,
      exit_code: null,
    }) ?? "";
    expect(timedOut).toContain("超时");
    expectPureChineseLabel(timedOut);

    const failed = queryOutcomeLabel({
      kind: "draft_smoke",
      exploratory: true,
      exit_code: 2,
    }) ?? "";
    expect(failed).toContain("退出");
    expectPureChineseLabel(failed);

    const background = queryOutcomeLabel({
      kind: "draft_smoke",
      exploratory: true,
      background: true,
    }) ?? "";
    expect(background).toContain("后台");
    expectPureChineseLabel(background);
  });

  it("renders Chinese service, tool and exploratory data badge in QueryRecord", () => {
    render(
      <QueryRecord
        service="sandbox-bash"
        query="Bash"
        output={draftRecord().output}
        defaultOpen
      />,
    );
    expect(screen.getByText("代码沙箱")).toBeTruthy();
    expect(screen.getByText("草稿试跑")).toBeTruthy();
    const badge = screen.getByText("探索性试跑");
    expect(badge.getAttribute("data-exploratory")).toBe("true");
    expect(screen.getByText(/探索性数据，不作正式依据/)).toBeTruthy();
    expect(screen.getByText(/42/)).toBeTruthy();
    expect(screen.queryByText("Bash")).toBeNull();
    expect(screen.queryByText("sandbox-bash")).toBeNull();
    expect(screen.queryByText(/领域服务返回成功，未核验/)).toBeNull();
  });

  it("renders exploratory badge through QueryRecordCard without raw codenames", () => {
    const { container } = render(<QueryRecordCard review={draftRecord()} />);
    expect(screen.getAllByText("草稿试跑").length).toBeGreaterThan(0);
    expect(screen.getByText("代码沙箱")).toBeTruthy();
    expect(screen.getByText("探索性试跑")).toBeTruthy();
    expect(container.textContent ?? "").not.toContain("sandbox-bash");
    expect(container.textContent ?? "").not.toContain("Bash");
  });

  it("does not show exploratory badge on ordinary domain query records", () => {
    render(
      <QueryRecord
        service="compound"
        query="search_compounds"
        output={{ ok: true, items: [] }}
      />,
    );
    expect(screen.queryByText("探索性试跑")).toBeNull();
    expect(screen.getByText("化合物库")).toBeTruthy();
  });
});
