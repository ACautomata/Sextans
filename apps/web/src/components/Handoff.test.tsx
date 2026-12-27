import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Artifact, HandoffDocument } from "@sextans/api-client";
import { HandoffDialog } from "./HandoffDialog";
import { HandoffPreviewDialog } from "./HandoffPreviewDialog";

const draft: HandoffDocument = {
  id: "h1",
  handoff_id: "h1",
  tenant_id: "t1",
  from_session_id: "s1",
  to_session_id: null,
  from_stage: "molecule",
  to_stage: "formulation",
  instruction: "优先成膜性能",
  prompt: "基于候选分子筛选配方。",
  payload: {
    candidates: [
      { molecule_id: "M-001", name: "1,3-丙烷磺酸内酯", rank: 1, rationale: "成膜好" },
      { molecule_id: "M-002", name: "碳酸乙烯酯", rank: 2, rationale: "常规溶剂" },
    ],
    criteria: { weights: { homo_ev: -1.0 } },
    evidence_refs: ["P-1"],
  },
  artifact_refs: ["art-1"],
  suggested_skills: ["literature_search"],
  redaction_notes: ["凭据"],
  status: "draft",
  created_by: "u1",
  created_at: "2026-01-01T00:00:00Z",
  confirmed_at: null,
  idempotency_key: null,
};

const artifact: Artifact = {
  id: "art-1",
  tenant_id: "t1",
  session_id: "s1",
  artifact_type: "molecule_candidates",
  title: "候选分子（2 个）",
  summary: "已排序",
  payload: {},
  status: "approved",
  created_at: "2026-01-01T00:00:00Z",
};

describe("HandoffDialog", () => {
  it("collects an optional instruction and generates the draft", () => {
    const onGenerate = vi.fn();
    render(
      <HandoffDialog
        targetLabel="配方筛查"
        onGenerate={onGenerate}
        onCancel={vi.fn()}
      />,
    );
    const dialog = screen.getByRole("dialog", { name: "交接说明" });
    expect(within(dialog).getByText("交接至配方筛查")).toBeInTheDocument();
    fireEvent.change(within(dialog).getByLabelText("交接说明（可选）"), {
      target: { value: "优先考虑成本" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "生成交接文档" }));
    expect(onGenerate).toHaveBeenCalledWith("优先考虑成本");
  });
});

describe("HandoffPreviewDialog", () => {
  it("shows target stage, artifacts, capabilities, downstream summary and editable content", () => {
    render(
      <HandoffPreviewDialog
        draft={draft}
        artifacts={[artifact]}
        onConfirm={vi.fn()}
        onCancel={vi.fn()}
      />,
    );
    const dialog = screen.getByRole("dialog", { name: "交接文档预览" });
    expect(within(dialog).getByText("目标阶段")).toBeInTheDocument();
    expect(within(dialog).getByText("配方筛查")).toBeInTheDocument();
    expect(within(dialog).getByText("优先成膜性能")).toBeInTheDocument();
    expect(within(dialog).getByText("候选分子（2 个）")).toBeInTheDocument();
    expect(within(dialog).getByText("文献检索")).toBeInTheDocument();
    expect(
      within(dialog).getByText(/仅可见交接文档与引用产物/),
    ).toBeInTheDocument();
    const prompt = within(dialog).getByLabelText("任务说明") as HTMLTextAreaElement;
    expect(prompt.value).toBe("基于候选分子筛选配方。");
  });

  it("sends user-edited prompt and checked payload items on confirm", () => {
    const onConfirm = vi.fn();
    render(
      <HandoffPreviewDialog
        draft={draft}
        artifacts={[artifact]}
        onConfirm={onConfirm}
        onCancel={vi.fn()}
      />,
    );
    const dialog = screen.getByRole("dialog", { name: "交接文档预览" });
    fireEvent.change(within(dialog).getByLabelText("任务说明"), {
      target: { value: "用户编辑后的任务说明" },
    });
    const second = within(dialog).getByRole("checkbox", {
      name: /碳酸乙烯酯/,
    }) as HTMLInputElement;
    expect(second.checked).toBe(true);
    fireEvent.click(second);
    expect(second.checked).toBe(false);
    fireEvent.click(within(dialog).getByRole("button", { name: "确认交接" }));

    expect(onConfirm).toHaveBeenCalledTimes(1);
    const edits = onConfirm.mock.calls[0][0];
    expect(edits.prompt).toBe("用户编辑后的任务说明");
    expect(edits.payload.candidates).toHaveLength(1);
    expect(edits.payload.candidates[0].molecule_id).toBe("M-001");
    expect(edits.payload.criteria).toEqual({ weights: { homo_ev: -1.0 } });
    expect(edits.payload.evidence_refs).toEqual(["P-1"]);
  });

  it("states when the whole conversation was included without information loss", () => {
    render(
      <HandoffPreviewDialog
        draft={{
          ...draft,
          context_report: {
            total_messages: 5,
            included_messages: 5,
            summarized_messages: 0,
            dropped_messages: 0,
            truncated_messages: 0,
            max_tokens: 24000,
          },
        }}
        onConfirm={vi.fn()}
        onCancel={vi.fn()}
      />,
    );
    const dialog = screen.getByRole("dialog", { name: "交接文档预览" });
    expect(
      within(dialog).getByText("已完整纳入当前会话的全部 5 条消息。"),
    ).toBeInTheDocument();
    expect(within(dialog).queryByText(/未提供上下文来源信息/)).not.toBeInTheDocument();
  });

  it("tells the user when older messages were condensed, dropped or truncated", () => {
    render(
      <HandoffPreviewDialog
        draft={{
          ...draft,
          context_report: {
            total_messages: 42,
            included_messages: 20,
            summarized_messages: 18,
            dropped_messages: 4,
            truncated_messages: 2,
            max_tokens: 24000,
          },
        }}
        onConfirm={vi.fn()}
        onCancel={vi.fn()}
      />,
    );
    const dialog = screen.getByRole("dialog", { name: "交接文档预览" });
    expect(within(dialog).getByText("上下文范围")).toBeInTheDocument();
    const note = within(dialog).getByText(/草稿可能未包含全部会话细节/);
    expect(note.textContent).toContain("当前会话共 42 条消息");
    expect(note.textContent).toContain("已纳入 20 条原文");
    expect(note.textContent).toContain("18 条较早消息仅以压缩摘录纳入");
    expect(note.textContent).toContain("4 条消息因长度限制未纳入");
    expect(note.textContent).toContain("2 条消息内容被截断");
    expect(note.textContent).not.toContain("完整纳入");
    expect(within(dialog).queryByText(/已完整纳入/)).not.toBeInTheDocument();
  });

  it("does not claim full coverage when the draft has no context report", () => {
    render(
      <HandoffPreviewDialog draft={draft} onConfirm={vi.fn()} onCancel={vi.fn()} />,
    );
    const dialog = screen.getByRole("dialog", { name: "交接文档预览" });
    expect(
      within(dialog).getByText(/未提供上下文来源信息，草稿可能未覆盖全部会话内容/),
    ).toBeInTheDocument();
    expect(within(dialog).queryByText(/已完整纳入/)).not.toBeInTheDocument();
  });

  it("checks and unchecks formulation components for the material handoff", () => {
    const onConfirm = vi.fn();
    const formulationDraft: HandoffDocument = {
      ...draft,
      from_stage: "formulation",
      to_stage: "material",
      payload: {
        formulation: {
          components: [
            { name: "LiPF6", role: "锂盐", ratio: 13 },
            { name: "EC", role: "溶剂", ratio: 30 },
          ],
          process_params: { temperature_c: 60 },
        },
        validation_report: { passed: true },
        evidence_refs: ["P-2"],
      },
    };
    render(
      <HandoffPreviewDialog
        draft={formulationDraft}
        onConfirm={onConfirm}
        onCancel={vi.fn()}
      />,
    );
    const dialog = screen.getByRole("dialog", { name: "交接文档预览" });
    fireEvent.click(within(dialog).getByRole("checkbox", { name: /LiPF6/ }));
    fireEvent.click(within(dialog).getByRole("button", { name: "确认交接" }));
    const edits = onConfirm.mock.calls[0][0];
    expect(edits.payload.formulation.components).toEqual([
      { name: "EC", role: "溶剂", ratio: 30 },
    ]);
    expect(edits.payload.formulation.process_params).toEqual({ temperature_c: 60 });
  });
});
