import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Artifact } from "@sextans/api-client";
import { FormulationCandidatesCard } from "./FormulationCandidatesCard";
import { MessageStream } from "./MessageStream";

function artifact(overrides: Partial<Artifact> = {}): Artifact {
  return {
    id: "art-form-1",
    tenant_id: "t1",
    session_id: "s1",
    artifact_type: "formulation_candidates",
    title: "候选配方：高镍三元电解液候选配方 A",
    summary: "高镍三元电解液候选配方 A 通过 3 条规则校验，含 1 条提示",
    payload: {
      candidates: [
        {
          name: "高镍三元电解液候选配方 A",
          components: [
            { name: "碳酸乙烯酯", role: "solvent", ratio: 0.3 },
            { name: "碳酸甲乙酯", role: "solvent", ratio: 0.45 },
            { name: "氟代碳酸乙烯酯", role: "additive", ratio: 0.05 },
            { name: "六氟磷酸锂", role: "lithium_salt", ratio: 0.2 },
          ],
          process_params: { temperature_c: 45, water_content_ppm: 12 },
          validation_report: {
            passed: true,
            rules_checked: 3,
            errors: 0,
            warnings: 1,
            findings: [
              {
                rule_key: "ratio.sum",
                description: "配方各组分配比之和应为 1",
                category: "ratio",
                severity: "error",
                passed: true,
                message: "配比之和为 1.00，符合要求",
              },
              {
                rule_key: "safety.additive_limit",
                description: "功能添加剂总配比不超过 0.10",
                category: "safety",
                severity: "error",
                passed: true,
                message: "additive 总配比 0.05 符合要求",
              },
              {
                rule_key: "cost.solvent_ratio_min",
                description: "溶剂总配比不低于 0.60",
                category: "cost",
                severity: "warning",
                passed: false,
                message: "solvent 总配比 0.75 超出范围",
              },
            ],
          },
          rationale: "",
        },
      ],
    },
    status: "pending_review",
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

function failingArtifact(): Artifact {
  const base = artifact();
  return {
    ...base,
    title: "候选配方：不合规配方",
    payload: {
      candidates: [
        {
          name: "不合规配方",
          components: [
            { name: "碳酸丙烯酯", role: "solvent", ratio: 0.5 },
            { name: "全氟辛酸", role: "additive", ratio: 0.1 },
          ],
          process_params: { water_content_ppm: 50 },
          validation_report: {
            passed: false,
            rules_checked: 2,
            errors: 1,
            warnings: 0,
            findings: [
              {
                rule_key: "regulatory.forbidden_substance",
                description: "不得使用法规禁用物质",
                category: "regulatory",
                severity: "error",
                passed: false,
                message: "检出禁用物质：全氟辛酸",
              },
              {
                rule_key: "ratio.sum",
                description: "配方各组分配比之和应为 1",
                category: "ratio",
                severity: "error",
                passed: true,
                message: "配比之和为 0.60，符合要求",
              },
            ],
          },
        },
      ],
    },
  };
}

describe("FormulationCandidatesCard", () => {
  it("renders composition, ratios, process params and rule validation report", () => {
    render(<FormulationCandidatesCard artifact={artifact()} onDecide={vi.fn()} />);
    expect(screen.getByText("产物 · 候选配方")).toBeInTheDocument();
    expect(screen.getByText("候选配方：高镍三元电解液候选配方 A")).toBeInTheDocument();
    expect(
      screen.getByText("高镍三元电解液候选配方 A 通过 3 条规则校验，含 1 条提示"),
    ).toBeInTheDocument();
    expect(screen.getByText("高镍三元电解液候选配方 A")).toBeInTheDocument();
    expect(screen.getByText("碳酸乙烯酯")).toBeInTheDocument();
    expect(screen.getByText("碳酸甲乙酯")).toBeInTheDocument();
    expect(screen.getByText("氟代碳酸乙烯酯")).toBeInTheDocument();
    expect(screen.getByText("六氟磷酸锂")).toBeInTheDocument();
    expect(screen.getAllByText("溶剂")).toHaveLength(2);
    expect(screen.getByText("添加剂")).toBeInTheDocument();
    expect(screen.getByText("锂盐")).toBeInTheDocument();
    expect(screen.getByText("30%")).toBeInTheDocument();
    expect(screen.getByText("45%")).toBeInTheDocument();
    expect(screen.getByText("5%")).toBeInTheDocument();
    expect(screen.getByText("20%")).toBeInTheDocument();
    expect(screen.getByText("工艺参数")).toBeInTheDocument();
    expect(screen.getByText("温度（℃）")).toBeInTheDocument();
    expect(screen.getByText("45")).toBeInTheDocument();
    expect(screen.getByText("水分（ppm）")).toBeInTheDocument();
    expect(screen.getByText("12")).toBeInTheDocument();
    expect(screen.getByText("规则校验报告")).toBeInTheDocument();
    expect(screen.getByText("通过 · 共校验 3 条规则，含 1 条提示")).toBeInTheDocument();
    expect(screen.getByText("配方各组分配比之和应为 1")).toBeInTheDocument();
    expect(screen.getByText("功能添加剂总配比不超过 0.10")).toBeInTheDocument();
    expect(screen.getByText("溶剂总配比不低于 0.60")).toBeInTheDocument();
    expect(screen.getAllByText("配比").length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText("安全")).toBeInTheDocument();
    expect(screen.getByText("成本")).toBeInTheDocument();
    expect(screen.getAllByText("硬约束")).toHaveLength(2);
    expect(screen.getByText("提示")).toBeInTheDocument();
    expect(screen.getByText("需关注")).toBeInTheDocument();
    expect(screen.getByText("待确认")).toBeInTheDocument();
  });

  it("renders a failed validation report with hard constraint failures", () => {
    render(<FormulationCandidatesCard artifact={failingArtifact()} onDecide={vi.fn()} />);
    expect(screen.getByText("未通过 · 1 条硬约束未满足")).toBeInTheDocument();
    expect(screen.getByText("法规")).toBeInTheDocument();
    expect(screen.getByText("不得使用法规禁用物质")).toBeInTheDocument();
    expect(screen.getByText("检出禁用物质：全氟辛酸")).toBeInTheDocument();
  });

  it("wires confirm and reject actions", () => {
    const onDecide = vi.fn();
    render(<FormulationCandidatesCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "确认" }));
    expect(onDecide).toHaveBeenCalledWith("confirm", undefined);
    fireEvent.click(screen.getByRole("button", { name: "拒绝" }));
    expect(onDecide).toHaveBeenCalledWith("reject", undefined);
  });

  it("supports editing candidate name, component ratios and process params", () => {
    const onDecide = vi.fn();
    render(<FormulationCandidatesCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
    fireEvent.change(screen.getByLabelText("候选配方名称"), {
      target: { value: "高镍三元电解液候选配方 A（优选）" },
    });
    const ratios = screen.getAllByLabelText("配比");
    expect(ratios).toHaveLength(4);
    fireEvent.change(ratios[0], { target: { value: "0.25" } });
    fireEvent.change(screen.getByLabelText("工艺参数 温度（℃）"), {
      target: { value: "40" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    expect(onDecide).toHaveBeenCalledOnce();
    const [action, payload] = onDecide.mock.calls[0];
    expect(action).toBe("edit");
    const candidate = (payload as { candidates: Array<Record<string, unknown>> }).candidates[0];
    expect(candidate.name).toBe("高镍三元电解液候选配方 A（优选）");
    const components = candidate.components as Array<Record<string, unknown>>;
    expect(components[0].ratio).toBe(0.25);
    expect(components[1].ratio).toBe(0.45);
    expect((candidate.process_params as Record<string, unknown>).temperature_c).toBe(40);
    expect((candidate.process_params as Record<string, unknown>).water_content_ppm).toBe(12);
  });

  it("waits for the PATCH to resolve and keeps the draft when saving fails", async () => {
    let settle: ((ok: boolean) => void) | null = null;
    const onDecide = vi.fn().mockImplementation(
      () =>
        new Promise<boolean>((resolve) => {
          settle = resolve;
        }),
    );
    render(<FormulationCandidatesCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
    fireEvent.change(screen.getByLabelText("候选配方名称"), {
      target: { value: "修订配方" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    expect(screen.getByLabelText("候选配方名称")).toHaveValue("修订配方");

    await act(async () => settle?.(false));
    expect(screen.getByRole("alert")).toHaveTextContent("保存失败，修改已保留，请重试");
    expect(screen.getByLabelText("候选配方名称")).toHaveValue("修订配方");

    const retrying = onDecide.mockImplementation(() => Promise.resolve(true));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "保存" }));
    });
    expect(retrying).toHaveBeenCalled();
    expect(screen.queryByLabelText("候选配方名称")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "确认" })).toBeInTheDocument();
  });

  it("rejects component ratios outside the 0 to 1 range", async () => {
    const onDecide = vi.fn().mockResolvedValue(true);
    render(<FormulationCandidatesCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
    const ratio = screen.getAllByLabelText("配比")[0];
    fireEvent.change(ratio, { target: { value: "-0.2" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "保存" }));
    });
    expect(screen.getByRole("alert")).toHaveTextContent("配比");
    expect(onDecide).not.toHaveBeenCalled();

    fireEvent.change(screen.getAllByLabelText("配比")[0], { target: { value: "1.5" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "保存" }));
    });
    expect(screen.getByRole("alert")).toHaveTextContent("配比");
    expect(onDecide).not.toHaveBeenCalled();
  });

  it("cancels editing without calling onDecide", () => {
    const onDecide = vi.fn();
    render(<FormulationCandidatesCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(onDecide).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "确认" })).toBeInTheDocument();
  });

  it("hides actions and shows resolved notes for approved, rejected and read-only artifacts", () => {
    const { rerender } = render(
      <FormulationCandidatesCard artifact={artifact({ status: "approved" })} onDecide={vi.fn()} />,
    );
    expect(screen.getByText("已确认 · 可作为计划与后续产物的依据")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认" })).not.toBeInTheDocument();
    rerender(
      <FormulationCandidatesCard artifact={artifact({ status: "rejected" })} onDecide={vi.fn()} />,
    );
    expect(screen.getByText("已拒绝 · 不会进入下游")).toBeInTheDocument();
    rerender(
      <FormulationCandidatesCard artifact={artifact()} onDecide={vi.fn()} readOnly />,
    );
    expect(screen.getByText("来自上级会话 · 只读")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认" })).not.toBeInTheDocument();
  });

  it("renders an empty state when the payload has no candidates", () => {
    render(
      <FormulationCandidatesCard
        artifact={artifact({ payload: { candidates: [] } })}
        onDecide={vi.fn()}
      />,
    );
    expect(screen.getByText("暂无候选配方")).toBeInTheDocument();
  });
});

describe("MessageStream formulation candidates", () => {
  it("renders formulation candidates artifacts with decision wiring", () => {
    const onDecideArtifact = vi.fn();
    render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        artifacts={[artifact()]}
        onDecideArtifact={onDecideArtifact}
      />,
    );
    expect(screen.getByText("候选配方：高镍三元电解液候选配方 A")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认" }));
    expect(onDecideArtifact).toHaveBeenCalledWith(
      expect.objectContaining({ id: "art-form-1" }),
      "confirm",
      undefined,
    );
  });

  it("renders referenced formulation candidates read-only", () => {
    render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        referencedArtifacts={[artifact({ status: "approved" })]}
      />,
    );
    const card = screen.getByText("来自上级会话 · 只读");
    expect(card).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认" })).not.toBeInTheDocument();
    const table = screen.getByRole("table");
    expect(within(table).getByText("碳酸乙烯酯")).toBeInTheDocument();
  });
});
