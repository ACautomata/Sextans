import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Artifact } from "@sextans/api-client";
import { MoleculeCandidatesCard } from "./MoleculeCandidatesCard";

function artifact(overrides: Partial<Artifact> = {}): Artifact {
  return {
    id: "art-1",
    tenant_id: "t1",
    session_id: "s1",
    artifact_type: "molecule_candidates",
    title: "候选分子（2 个）",
    summary: "已按 2 个候选分子排序，前列：M-002、M-001",
    payload: {
      candidates: [
        {
          molecule_id: "M-002",
          name: "碳酸乙烯酯",
          smiles: "C1COC(=O)O1",
          rank: 1,
          score: 1.5,
          properties: { homo_ev: -7.1, lumo_ev: 0.3, logp: -0.3 },
          rationale: "HOMO 能级 -7.1（权重 -1，越低越好）；logP -0.3（权重 -0.5，越低越好）",
        },
        {
          molecule_id: "M-001",
          name: "1,3-丙烷磺酸内酯",
          smiles: "O=S1(=O)CCCO1",
          rank: 2,
          score: 0.31,
          properties: { homo_ev: -6.8, lumo_ev: 0.4, logp: -0.2 },
          rationale: "HOMO 能级 -6.8（权重 -1，越低越好）",
        },
      ],
      criteria: { weights: { homo_ev: -1, logp: -0.5 }, ranges: {}, top_k: 10 },
    },
    status: "pending_review",
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

describe("MoleculeCandidatesCard", () => {
  it("renders molecule ids, names, property table and ranking rationale", () => {
    render(<MoleculeCandidatesCard artifact={artifact()} onDecide={vi.fn()} />);
    expect(screen.getByText("候选分子")).toBeInTheDocument();
    expect(screen.getByText("候选分子（2 个）")).toBeInTheDocument();
    expect(screen.getByText("已按 2 个候选分子排序，前列：M-002、M-001")).toBeInTheDocument();
    expect(screen.getByText("M-002")).toBeInTheDocument();
    expect(screen.getByText("碳酸乙烯酯")).toBeInTheDocument();
    expect(screen.getByText("M-001")).toBeInTheDocument();
    expect(screen.getByText("1,3-丙烷磺酸内酯")).toBeInTheDocument();
    expect(screen.getByText("HOMO -7.1")).toBeInTheDocument();
    expect(screen.getByText("LUMO 0.3")).toBeInTheDocument();
    expect(screen.getByText("logP -0.3")).toBeInTheDocument();
    expect(screen.getByText(/HOMO 能级 -7.1（权重 -1，越低越好）/)).toBeInTheDocument();
    expect(screen.getByText("待确认")).toBeInTheDocument();
  });

  it("wires confirm and reject actions", () => {
    const onDecide = vi.fn();
    render(<MoleculeCandidatesCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "确认产物" }));
    expect(onDecide).toHaveBeenCalledWith("confirm", undefined);
    fireEvent.click(screen.getByRole("button", { name: "拒绝产物" }));
    expect(onDecide).toHaveBeenCalledWith("reject", undefined);
  });

  it("supports editing candidate names and rationales before saving", () => {
    const onDecide = vi.fn();
    render(<MoleculeCandidatesCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑产物" }));
    const nameInputs = screen.getAllByLabelText("名称");
    expect(nameInputs).toHaveLength(2);
    fireEvent.change(nameInputs[0], { target: { value: "碳酸乙烯酯（优选）" } });
    const rationaleInputs = screen.getAllByLabelText("排序理由");
    fireEvent.change(rationaleInputs[0], { target: { value: "人工确认：成膜性能更佳" } });
    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    expect(onDecide).toHaveBeenCalledOnce();
    const [action, payload] = onDecide.mock.calls[0];
    expect(action).toBe("edit");
    const candidates = (payload as { candidates: Array<Record<string, unknown>> }).candidates;
    expect(candidates[0].name).toBe("碳酸乙烯酯（优选）");
    expect(candidates[0].rationale).toBe("人工确认：成膜性能更佳");
    expect(candidates[1].name).toBe("1,3-丙烷磺酸内酯");
  });

  it("keeps the draft and shows an error when saving fails, and leaves edit mode on success", async () => {
    let settle: ((ok: boolean) => void) | null = null;
    const onDecide = vi.fn().mockImplementation(
      () =>
        new Promise<boolean>((resolve) => {
          settle = resolve;
        }),
    );
    render(<MoleculeCandidatesCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑产物" }));
    fireEvent.change(screen.getAllByLabelText("名称")[0], {
      target: { value: "碳酸乙烯酯（修订）" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    expect(screen.getAllByLabelText("名称")[0]).toHaveValue("碳酸乙烯酯（修订）");

    await act(async () => settle?.(false));
    expect(screen.getByRole("alert")).toHaveTextContent("保存失败，修改已保留，请重试");
    expect(screen.getAllByLabelText("名称")[0]).toHaveValue("碳酸乙烯酯（修订）");

    onDecide.mockImplementation(() => Promise.resolve(true));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    });
    expect(screen.queryByLabelText("名称")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "确认产物" })).toBeInTheDocument();
  });

  it("keeps the draft and allows retry when saving throws", async () => {
    const onDecide = vi
      .fn()
      .mockRejectedValueOnce(new Error("network down"))
      .mockResolvedValueOnce(true);
    render(<MoleculeCandidatesCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑产物" }));
    fireEvent.change(screen.getAllByLabelText("名称")[0], {
      target: { value: "碳酸乙烯酯（修订）" },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    });
    expect(screen.getByRole("alert")).toHaveTextContent("保存失败，修改已保留，请重试");
    expect(screen.getAllByLabelText("名称")[0]).toHaveValue("碳酸乙烯酯（修订）");

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    });
    expect(onDecide).toHaveBeenCalledTimes(2);
    expect(screen.queryByLabelText("名称")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "确认产物" })).toBeInTheDocument();
  });

  it("cancels editing without calling onDecide", () => {
    const onDecide = vi.fn();
    render(<MoleculeCandidatesCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑产物" }));
    fireEvent.click(screen.getByRole("button", { name: "取消编辑" }));
    expect(onDecide).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "确认产物" })).toBeInTheDocument();
  });

  it("hides actions and shows resolved notes for approved and rejected artifacts", () => {
    const { rerender } = render(
      <MoleculeCandidatesCard artifact={artifact({ status: "approved" })} onDecide={vi.fn()} />,
    );
    expect(screen.getByText("已确认")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认产物" })).not.toBeInTheDocument();
    rerender(
      <MoleculeCandidatesCard artifact={artifact({ status: "rejected" })} onDecide={vi.fn()} />,
    );
    expect(screen.getByText("已拒绝")).toBeInTheDocument();
  });

  it("renders an empty state when the payload has no candidates", () => {
    render(
      <MoleculeCandidatesCard
        artifact={artifact({ payload: { candidates: [] } })}
        onDecide={vi.fn()}
      />,
    );
    const table = screen.getByRole("table");
    expect(within(table).queryAllByRole("row")).toHaveLength(1);
    expect(screen.getByText("暂无候选分子")).toBeInTheDocument();
  });
});


describe("MoleculeCandidatesCard validation", () => {
  it("shows the complete report for an indeterminate exploration without offering confirmation", () => {
    render(
      <MoleculeCandidatesCard
        artifact={artifact({
          validation_state: "indeterminate",
          validation_report: {
            status: "indeterminate",
            scope: { covered: [], limitations: ["缺少外部物性来源"] },
            indeterminate: [{ code: "property_indeterminate", message: "缺少 logP" }],
          },
        })}
        onDecide={vi.fn()}
      />,
    );
    expect(screen.getByText("无法判定")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认产物" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByText("查看完整原始核验报告"));
    expect(screen.getByText(/property_indeterminate/)).toBeInTheDocument();
  });
});
