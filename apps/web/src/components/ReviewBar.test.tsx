import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ReviewBar } from "./ReviewBar";
import type { ReviewRecord } from "../stream";

function makeReview(overrides: Partial<ReviewRecord> = {}): ReviewRecord {
  return {
    toolCallId: "call-1",
    toolName: "search_compounds",
    mcpServer: "compound",
    input: { query: "成膜添加剂", top_k: 5 },
    decision: "allow",
    reason: "常规查询，符合当前任务范围",
    rule: "classifier",
    reviewMode: "auto",
    status: "reviewed",
    ...overrides,
  };
}

describe("ReviewBar", () => {
  it("renders allow decision in domain language", () => {
    render(<ReviewBar review={makeReview()} />);
    expect(screen.getByText("自动审核")).toBeTruthy();
    expect(screen.getByText("已放行")).toBeTruthy();
    expect(screen.getByText("化合物库检索")).toBeTruthy();
    expect(screen.getByText("常规查询，符合当前任务范围")).toBeTruthy();
  });

  it("renders escalate and deny decisions", () => {
    const { rerender } = render(
      <ReviewBar review={makeReview({ decision: "escalate", reason: "批量检索需您确认" })} />,
    );
    expect(screen.getByText("自动审核")).toBeTruthy();
    expect(screen.getByText("需您确认")).toBeTruthy();
    rerender(<ReviewBar review={makeReview({ decision: "deny", reason: "超出当前任务范围" })} />);
    expect(screen.getByText("自动审核")).toBeTruthy();
    expect(screen.getByText("已拒绝")).toBeTruthy();
    expect(screen.getByText("超出当前任务范围")).toBeTruthy();
  });

  it("expands query parameters and results", () => {
    render(
      <ReviewBar
        review={makeReview({ status: "success", output: { ok: true, items: [1] } })}
      />,
    );
    fireEvent.click(screen.getByText("查看参数"));
    expect(screen.getByText(/"query": "成膜添加剂"/)).toBeTruthy();
    expect(screen.getByText(/"items": \[/)).toBeTruthy();
  });
});
