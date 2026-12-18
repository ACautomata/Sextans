import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { ReviewRecord } from "../stream";
import { MessageStream } from "./MessageStream";
import { QueryRecordCard } from "./QueryRecordCard";

function makeReview(overrides: Partial<ReviewRecord> = {}): ReviewRecord {
  return {
    toolCallId: "call-1",
    toolName: "search_compounds",
    mcpServer: "compound",
    input: { query: "碳酸乙烯酯", top_k: 5 },
    decision: "allow",
    reason: "常规查询，符合当前任务范围",
    rule: "classifier",
    reviewMode: "auto",
    status: "success",
    durationMs: 37,
    output: {
      ok: true,
      schema_version: "1",
      query: "碳酸乙烯酯",
      items: [
        {
          compound_id: "c1",
          name: "碳酸乙烯酯",
          cas_number: "96-49-1",
          smiles: "C1COC(=O)O1",
          molecular_formula: "C3H4O3",
          molecular_weight: 88.06,
          properties: { homo_ev: -7.1 },
          source: "seed",
        },
        {
          compound_id: "c2",
          name: "氟代碳酸乙烯酯",
          cas_number: "114435-02-8",
          smiles: "O=C1OCC(F)O1",
          molecular_formula: "C3H3FO3",
          molecular_weight: 106.05,
          properties: {},
          source: "seed",
        },
      ],
      total: 2,
      summary: "检索「碳酸乙烯酯」共命中 2 个化合物",
    },
    ...overrides,
  };
}

describe("QueryRecordCard", () => {
  it("shows the compound library service name, summary and expands to params and result table", () => {
    render(<QueryRecordCard review={makeReview()} />);
    expect(screen.getByText("化合物库")).toBeInTheDocument();
    expect(screen.getByText("化合物检索")).toBeInTheDocument();
    expect(screen.getByText("完成")).toBeInTheDocument();
    expect(screen.getByText("37 ms")).toBeInTheDocument();
    expect(screen.getByText("检索「碳酸乙烯酯」共命中 2 个化合物")).toBeInTheDocument();
    expect(screen.queryByText("参数")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { expanded: false }));

    expect(screen.getByText("参数")).toBeInTheDocument();
    expect(screen.getByText(/"query": "碳酸乙烯酯"/)).toBeInTheDocument();
    expect(screen.getByText("结果")).toBeInTheDocument();
    expect(screen.getByText("名称")).toBeInTheDocument();
    expect(screen.getByText("CAS 号")).toBeInTheDocument();
    expect(screen.getByText("碳酸乙烯酯")).toBeInTheDocument();
    expect(screen.getByText("96-49-1")).toBeInTheDocument();
    expect(screen.getByText("氟代碳酸乙烯酯")).toBeInTheDocument();
    expect(screen.getByText("88.06")).toBeInTheDocument();
  });

  it("renders a running query record without results", () => {
    render(
      <QueryRecordCard
        review={makeReview({ status: "running", output: undefined, durationMs: undefined })}
      />,
    );
    expect(screen.getByText("运行中")).toBeInTheDocument();
    expect(screen.queryByText("结果")).not.toBeInTheDocument();
  });

  it("renders a failed query record with the contract error message", () => {
    render(
      <QueryRecordCard
        review={makeReview({
          status: "error",
          output: {
            ok: false,
            error: {
              code: "NOT_FOUND",
              message: "未找到该化合物",
              retryable: false,
              details: {},
            },
          },
        })}
      />,
    );
    expect(screen.getByText("失败")).toBeInTheDocument();
    expect(screen.getByText("未找到该化合物")).toBeInTheDocument();
  });

  it("renders a single compound detail result table", () => {
    render(
      <QueryRecordCard
        review={makeReview({
          toolName: "get_compound",
          input: { compound_id: "c1" },
          output: {
            ok: true,
            schema_version: "1",
            compound: {
              compound_id: "c1",
              name: "碳酸乙烯酯",
              cas_number: "96-49-1",
              smiles: "C1COC(=O)O1",
              molecular_formula: "C3H4O3",
              molecular_weight: 88.06,
              properties: {},
              source: "seed",
            },
            summary: "碳酸乙烯酯（CAS 96-49-1）",
          },
        })}
      />,
    );
    expect(screen.getByText("化合物详情")).toBeInTheDocument();
    expect(screen.getByText("碳酸乙烯酯（CAS 96-49-1）")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { expanded: false }));
    expect(screen.getByText("96-49-1")).toBeInTheDocument();
  });
});

describe("MessageStream query records", () => {
  it("renders an expandable query record in the message stream with the 化合物库 service name", () => {
    render(
      <MessageStream messages={[]} streamingText={null} error={null} reviews={[makeReview()]} />,
    );
    expect(screen.getByText("化合物库")).toBeInTheDocument();
    expect(screen.getByText("自动审核 · 已放行")).toBeInTheDocument();
    const toggle = screen
      .getAllByRole("button", { expanded: false })
      .find((button) => button.textContent?.includes("化合物检索"));
    expect(toggle).toBeTruthy();
    fireEvent.click(toggle!);
    expect(screen.getByText("结果")).toBeInTheDocument();
    expect(screen.getByText("碳酸乙烯酯")).toBeInTheDocument();
  });

  it("does not render a query record for denied queries", () => {
    render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        reviews={[makeReview({ status: "error", decision: "deny", output: undefined })]}
      />,
    );
    expect(screen.getByText("自动审核 · 已拒绝")).toBeInTheDocument();
    expect(screen.queryByText("化合物检索")).not.toBeInTheDocument();
  });

  it("uses domain language only", () => {
    render(
      <MessageStream messages={[]} streamingText={null} error={null} reviews={[makeReview()]} />,
    );
    const text = document.body.textContent ?? "";
    expect(text).not.toMatch(/MCP|ToolCall|compound-library|search_compounds/i);
  });
});
