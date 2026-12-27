import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  ArtifactCard,
  AssistantReply,
  HandoffDocumentCard,
  HumanConfirmCard,
  QueryRecord,
  ReviewBar,
  UserInstructionBlock,
} from "./message-elements";

describe("message stream elements", () => {
  it("renders a user instruction block", () => {
    render(<UserInstructionBlock>找适合高镍三元电解液的成膜添加剂</UserInstructionBlock>);
    expect(screen.getByText("找适合高镍三元电解液的成膜添加剂")).toBeInTheDocument();
  });

  it("renders an assistant reply with the 助 marker", () => {
    render(<AssistantReply>我先检索文献。</AssistantReply>);
    expect(screen.getByText("助")).toBeInTheDocument();
    expect(screen.getByText("我先检索文献。")).toBeInTheDocument();
  });

  it("marks a cancelled assistant reply as stopped", () => {
    render(<AssistantReply cancelled>已输出的部分</AssistantReply>);
    expect(screen.getByText("已输出的部分")).toBeInTheDocument();
    expect(screen.getByText("已停止生成")).toBeInTheDocument();
  });

  it("renders a query record collapsed and expands to params, evidence and result table", () => {
    render(
      <QueryRecord
        service="knowledge"
        query="search_knowledge"
        status="done"
        duration="1.4s"
        summary="命中 6 篇文献、3 篇专利"
        params={{ query: "NCM811 CEI", top_k: 8 }}
        evidence={[
          {
            title: "Sulfur-containing additives",
            source: "Journal of Power Sources, 2023",
            snippet: "PS 在 4.5 V 下优先氧化形成致密 CEI。",
          },
        ]}
        table={{ columns: ["化合物", "评分"], rows: [["PS", 0.91]] }}
      />,
    );

    expect(screen.getByText("知识库")).toBeInTheDocument();
    expect(screen.getByText("知识库检索")).toBeInTheDocument();
    expect(screen.getByText("完成")).toBeInTheDocument();
    expect(screen.getByText("命中 6 篇文献、3 篇专利")).toBeInTheDocument();
    expect(screen.queryByText("文献依据")).not.toBeInTheDocument();

    const toggle = screen.getByRole("button", { expanded: false });
    fireEvent.click(toggle);

    expect(screen.getByRole("button", { expanded: true })).toBeInTheDocument();
    expect(screen.getByText("参数")).toBeInTheDocument();
    expect(screen.getByText("文献依据")).toBeInTheDocument();
    expect(screen.getByText("Sulfur-containing additives")).toBeInTheDocument();
    expect(screen.getByText("结果")).toBeInTheDocument();
    expect(screen.getByText("PS")).toBeInTheDocument();
  });

  it("renders the auto review bar in domain language", () => {
    const { rerender } = render(
      <ReviewBar decision="escalate" reason="本次批量查询涉及 42 个分子，需您确认后继续。" />,
    );
    expect(screen.getByText("自动审核")).toBeInTheDocument();
    expect(screen.getByText("需您确认")).toBeInTheDocument();
    expect(screen.getByText("本次批量查询涉及 42 个分子，需您确认后继续。")).toBeInTheDocument();

    rerender(<ReviewBar decision="allow" reason="常规查询，自动放行。" />);
    expect(screen.getByText("放行")).toBeInTheDocument();

    rerender(<ReviewBar decision="deny" reason="超出数据范围。" />);
    expect(screen.getByText("拒绝")).toBeInTheDocument();
  });

  it("renders a pending human confirm card and wires its actions", () => {
    const onConfirm = vi.fn();
    const onEdit = vi.fn();
    const onReject = vi.fn();
    render(
      <HumanConfirmCard
        title="是否对 42 个候选化合物执行批量物性评估？"
        detail="将查询物性数据库，预计耗时约 40 秒。"
        onConfirm={onConfirm}
        onEdit={onEdit}
        onReject={onReject}
      />,
    );
    expect(screen.getByText("需要您确认：是否对 42 个候选化合物执行批量物性评估？")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认执行" }));
    fireEvent.click(screen.getByRole("button", { name: "编辑参数" }));
    fireEvent.click(screen.getByRole("button", { name: "拒绝执行" }));
    expect(onConfirm).toHaveBeenCalledOnce();
    expect(onEdit).toHaveBeenCalledOnce();
    expect(onReject).toHaveBeenCalledOnce();
  });

  it("renders resolved human confirm states without action buttons", () => {
    render(
      <HumanConfirmCard
        title="是否执行批量物性评估？"
        detail="详情"
        status="approved"
        resolvedBy="用户 · 12:04"
      />,
    );
    expect(screen.getByText("已确认")).toBeInTheDocument();
    expect(screen.getByText("用户 · 12:04")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认执行" })).not.toBeInTheDocument();
  });

  it("renders an artifact card with kind, status and actions", () => {
    const onConfirm = vi.fn();
    render(
      <ArtifactCard kind="molecule_candidates" title="候选分子（3 个）" onConfirm={onConfirm}>
        <p>M-001 PS</p>
      </ArtifactCard>,
    );
    expect(screen.getByText("候选分子")).toBeInTheDocument();
    expect(screen.getByText("候选分子（3 个）")).toBeInTheDocument();
    expect(screen.getByText("待确认")).toBeInTheDocument();
    expect(screen.getByText("M-001 PS")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认产物" }));
    expect(onConfirm).toHaveBeenCalledOnce();
  });

  it("shows approved and rejected status without extra notes", () => {
    const { rerender } = render(
      <ArtifactCard kind="formulation_candidates" title="候选配方（3 组）" status="approved" />,
    );
    expect(screen.getByText("已确认")).toBeInTheDocument();
    rerender(
      <ArtifactCard kind="formulation_candidates" title="候选配方（3 组）" status="rejected" />,
    );
    expect(screen.getByText("已拒绝")).toBeInTheDocument();
  });

  it("normalizes separator dots in artifact and handoff titles", () => {
    render(
      <HandoffDocumentCard fromTitle="高镍三元电解液添加剂筛查 · 配方筛查" summary="已确认交接。" />,
    );
    expect(screen.getByText("来自「高镍三元电解液添加剂筛查：配方筛查」的交接文档")).toBeInTheDocument();
  });

  it("renders a handoff document card in domain language", () => {
    render(
      <HandoffDocumentCard
        fromTitle="高镍三元电解液添加剂筛查"
        summary="基于上级会话确认的 3 个候选分子，进入配方筛查阶段。"
        artifactRefs={["候选分子（3 个）"]}
        suggestedCapabilities={["formulation-screening", "formulation-rules"]}
      />,
    );
    expect(
      screen.getByText("来自「高镍三元电解液添加剂筛查」的交接文档"),
    ).toBeInTheDocument();
    expect(screen.getByText("基于上级会话确认的 3 个候选分子，进入配方筛查阶段。")).toBeInTheDocument();
    expect(screen.getByText("引用产物：候选分子（3 个）")).toBeInTheDocument();
    expect(screen.getByText("配方筛查")).toBeInTheDocument();
    expect(screen.getByText("配方规则校验")).toBeInTheDocument();
  });
});
