import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { ReviewRecord } from "../stream";
import { MessageStream } from "./MessageStream";
import { QueryRecordCard, evidenceFor } from "./QueryRecordCard";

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

function makeKnowledgeReview(overrides: Partial<ReviewRecord> = {}): ReviewRecord {
  return makeReview({
    toolName: "search_knowledge",
    mcpServer: "knowledge",
    input: { query: "成膜添加剂", top_k: 8 },
    output: {
      ok: true,
      schema_version: "1",
      query: "成膜添加剂",
      passages: [
        {
          passage_id: "p1",
          corpus_id: "c1",
          source_type: "literature",
          title: "高镍三元正极电解液成膜添加剂研究进展",
          authors_or_assignee: "张伟, 李娜",
          year: 2023,
          identifier: "10.1000/sextans.2023.001",
          locator: { page: 3, section: "2 成膜添加剂作用机理" },
          excerpt: "碳酸亚乙烯酯（VC）在正极表面优先氧化，形成致密的正极电解质界面膜。",
          score: 0.82,
          url: "https://example.org/lit",
        },
        {
          passage_id: "p2",
          corpus_id: "c2",
          source_type: "patent",
          title: "一种高镍三元锂电池电解液及添加剂",
          authors_or_assignee: "宁德时代新能源科技股份有限公司",
          year: 2022,
          identifier: "CN114123456A",
          locator: { section: "实施例 1" },
          excerpt: "电解液包含质量分数为 1% 的碳酸亚乙烯酯。",
          score: 0.64,
        },
      ],
      total: 2,
      fallback: null,
      low_confidence: false,
      summary: "检索「成膜添加剂」共命中 2 条文献依据",
    },
    ...overrides,
  });
}

describe("QueryRecordCard knowledge evidence", () => {
  it("shows 文献依据 with traceable original location and excerpt", () => {
    render(<QueryRecordCard review={makeKnowledgeReview()} />);
    expect(screen.getByText("知识库")).toBeInTheDocument();
    expect(screen.getByText("知识库检索")).toBeInTheDocument();
    expect(screen.getByText("检索「成膜添加剂」共命中 2 条文献依据")).toBeInTheDocument();
    expect(screen.queryByText("文献依据")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { expanded: false }));

    expect(screen.getByText("文献依据")).toBeInTheDocument();
    expect(screen.getByText("高镍三元正极电解液成膜添加剂研究进展")).toBeInTheDocument();
    expect(screen.getByText("文献")).toBeInTheDocument();
    expect(screen.getByText("张伟, 李娜")).toBeInTheDocument();
    expect(screen.getByText("2023")).toBeInTheDocument();
    expect(screen.getByText("10.1000/sextans.2023.001")).toBeInTheDocument();
    expect(screen.getByText("2 成膜添加剂作用机理")).toBeInTheDocument();
    expect(screen.getByText("第 3 页")).toBeInTheDocument();
    expect(
      screen.getByText("碳酸亚乙烯酯（VC）在正极表面优先氧化，形成致密的正极电解质界面膜。"),
    ).toBeInTheDocument();
    expect(screen.getByText("一种高镍三元锂电池电解液及添加剂")).toBeInTheDocument();
    expect(screen.getByText("专利")).toBeInTheDocument();
    expect(screen.getByText("宁德时代新能源科技股份有限公司")).toBeInTheDocument();
    expect(screen.getByText("2022")).toBeInTheDocument();
    expect(screen.getByText("CN114123456A")).toBeInTheDocument();
    expect(screen.getByText("实施例 1")).toBeInTheDocument();
    expect(screen.queryByText("结果")).not.toBeInTheDocument();
  });

  it("shows 文献依据 for a fetched passage", () => {
    render(
      <QueryRecordCard
        review={makeKnowledgeReview({
          toolName: "fetch_passage",
          input: { passage_id: "p1" },
          output: {
            ok: true,
            schema_version: "1",
            passage: {
              passage_id: "p1",
              document_id: "d1",
              corpus_id: "c1",
              source_type: "internal_report",
              title: "电解液配方内部规范",
              authors_or_assignee: "研发中心",
              year: 2024,
              identifier: "SOP-EL-001",
              locator: { section: "3.2 成膜添加剂" },
              content: "成膜添加剂总添加量控制在 3–8 wt%。",
              excerpt: "成膜添加剂总添加量控制在 3–8 wt%。",
            },
            summary: "电解液配方内部规范 · 3.2 成膜添加剂",
          },
        })}
      />,
    );
    expect(screen.getByText("文献片段读取")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { expanded: false }));
    expect(screen.getByText("文献依据")).toBeInTheDocument();
    expect(screen.getByText("电解液配方内部规范")).toBeInTheDocument();
    expect(screen.getByText("内部报告")).toBeInTheDocument();
    expect(screen.getByText("研发中心")).toBeInTheDocument();
    expect(screen.getByText("2024")).toBeInTheDocument();
    expect(screen.getByText("SOP-EL-001")).toBeInTheDocument();
    expect(screen.getByText("3.2 成膜添加剂")).toBeInTheDocument();
  });

  it("returns no evidence for failed or empty knowledge results", () => {
    expect(evidenceFor({ ok: false, error: { code: "INVALID_INPUT" } })).toBeUndefined();
    expect(evidenceFor({ ok: true, passages: [] })).toBeUndefined();
    expect(evidenceFor({ ok: true, items: [] })).toBeUndefined();
  });

  it("uses domain language only for knowledge query records", () => {
    render(<QueryRecordCard review={makeKnowledgeReview()} />);
    fireEvent.click(screen.getByRole("button", { expanded: false }));
    const text = document.body.textContent ?? "";
    expect(text).not.toMatch(/EvidenceCard|MCP|ToolCall|passage_id|knowledge-library|search_knowledge/i);
  });
});

describe("MessageStream query records", () => {
  it("renders an expandable query record in the message stream with the 化合物库 service name", () => {
    render(
      <MessageStream messages={[]} streamingText={null} error={null} reviews={[makeReview()]} />,
    );
    expect(screen.getByText("化合物库")).toBeInTheDocument();
    expect(screen.getByText("已放行")).toBeInTheDocument();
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
    expect(screen.getByText("已拒绝")).toBeInTheDocument();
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
