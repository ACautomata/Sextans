import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError, type Artifact } from "@sextans/api-client";
import { ExperimentPlanCard } from "./ExperimentPlanCard";
import { MessageStream } from "./MessageStream";

function artifact(overrides: Partial<Artifact> = {}): Artifact {
  return {
    id: "art-plan-1",
    tenant_id: "t1",
    session_id: "s1",
    artifact_type: "experiment_plan",
    title: "实验方案：高镍三元电解液候选配方 A",
    summary: "电解液配制实验方案（v2），含 2 个章节、2 个步骤、2 项物料",
    payload: {
      template_id: "electrolyte_preparation",
      template_name: "电解液配制实验方案",
      template_version: 2,
      title: "实验方案：高镍三元电解液候选配方 A",
      objective: "验证候选配方在高镍三元正极体系中的成膜与循环性能",
      sections: [
        { title: "实验目的", content: "验证候选配方在高镍三元正极体系中的成膜与循环性能" },
        {
          title: "配方组成",
          content: "配方名称：高镍三元电解液候选配方 A\n碳酸乙烯酯（溶剂，30%）",
        },
      ],
      steps: [
        {
          order: 1,
          title: "原料准备与称量",
          description: "按物料清单称量各组分，配制总量 100 g。",
          duration_min: 30,
        },
        {
          order: 2,
          title: "水分与电导率检测",
          description: "使用卡尔费休水分仪检测成品水分。",
          duration_min: 15,
        },
      ],
      bill_of_materials: [
        {
          name: "碳酸乙烯酯",
          role: "溶剂",
          ratio: 0.3,
          amount: 30,
          unit: "g",
          note: "",
        },
        {
          name: "六氟磷酸锂",
          role: "锂盐",
          ratio: 0.2,
          amount: 20,
          unit: "g",
          note: "分批加入",
        },
      ],
      params: { formulation_name: "高镍三元电解液候选配方 A" },
      evidence_refs: ["P-1"],
    },
    status: "pending_review",
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

describe("ExperimentPlanCard", () => {
  it("renders sections, steps and bill of materials", () => {
    render(<ExperimentPlanCard artifact={artifact()} onDecide={vi.fn()} onExport={vi.fn()} />);
    expect(screen.getByText("实验方案")).toBeInTheDocument();
    expect(screen.getByText("实验方案：高镍三元电解液候选配方 A")).toBeInTheDocument();
    expect(screen.getByText("模板：电解液配制实验方案（第 2 版）")).toBeInTheDocument();
    expect(
      screen.getByText("实验目的：验证候选配方在高镍三元正极体系中的成膜与循环性能"),
    ).toBeInTheDocument();
    expect(screen.getByText("章节")).toBeInTheDocument();
    expect(screen.getByText("配方组成")).toBeInTheDocument();
    expect(screen.getByText("配方名称：高镍三元电解液候选配方 A")).toBeInTheDocument();
    expect(screen.getByText("碳酸乙烯酯（溶剂，30%）")).toBeInTheDocument();
    expect(screen.getByText("实验步骤")).toBeInTheDocument();
    expect(screen.getByText("1. 原料准备与称量")).toBeInTheDocument();
    expect(screen.getByText("预计耗时：30 分钟")).toBeInTheDocument();
    expect(screen.getByText("2. 水分与电导率检测")).toBeInTheDocument();
    expect(screen.getByText("使用卡尔费休水分仪检测成品水分。")).toBeInTheDocument();
    expect(screen.getByText("物料清单")).toBeInTheDocument();
    const table = screen.getByRole("table");
    expect(within(table).getByText("碳酸乙烯酯")).toBeInTheDocument();
    expect(within(table).getByText("30%")).toBeInTheDocument();
    expect(within(table).getByText("30")).toBeInTheDocument();
    expect(within(table).getByText("六氟磷酸锂")).toBeInTheDocument();
    expect(within(table).getByText("分批加入")).toBeInTheDocument();
    expect(screen.getByText("文献依据")).toBeInTheDocument();
    expect(screen.getByText("P-1")).toBeInTheDocument();
    expect(screen.getByText("待确认")).toBeInTheDocument();
  });

  it("wires confirm and reject actions", () => {
    const onDecide = vi.fn();
    render(<ExperimentPlanCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "确认产物" }));
    expect(onDecide).toHaveBeenCalledWith("confirm", undefined);
    fireEvent.click(screen.getByRole("button", { name: "拒绝产物" }));
    expect(onDecide).toHaveBeenCalledWith("reject", undefined);
  });

  it("supports editing title, sections, steps and bill of materials", () => {
    const onDecide = vi.fn();
    render(<ExperimentPlanCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑产物" }));
    fireEvent.change(screen.getByLabelText("实验方案标题"), {
      target: { value: "实验方案：高镍三元电解液候选配方 A（修订）" },
    });
    fireEvent.change(screen.getByLabelText("章节标题 1"), {
      target: { value: "实验目标" },
    });
    fireEvent.change(screen.getByLabelText("章节内容 2"), {
      target: { value: "更新后的配方组成" },
    });
    fireEvent.change(screen.getByLabelText("步骤标题 1"), {
      target: { value: "原料称量" },
    });
    fireEvent.change(screen.getByLabelText("步骤耗时 1"), { target: { value: "45" } });
    fireEvent.change(screen.getByLabelText("物料用量 1"), { target: { value: "25" } });
    fireEvent.change(screen.getByLabelText("物料名称 2"), {
      target: { value: "六氟磷酸锂（电池级）" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    expect(onDecide).toHaveBeenCalledOnce();
    const [action, payload] = onDecide.mock.calls[0];
    expect(action).toBe("edit");
    const updated = payload as Record<string, unknown>;
    expect(updated.title).toBe("实验方案：高镍三元电解液候选配方 A（修订）");
    const sections = updated.sections as Array<Record<string, unknown>>;
    expect(sections[0].title).toBe("实验目标");
    expect(sections[1].content).toBe("更新后的配方组成");
    const steps = updated.steps as Array<Record<string, unknown>>;
    expect(steps[0].title).toBe("原料称量");
    expect(steps[0].duration_min).toBe(45);
    expect(steps[1].order).toBe(2);
    const materials = updated.bill_of_materials as Array<Record<string, unknown>>;
    expect(materials[0].amount).toBe(25);
    expect(materials[0].ratio).toBe(0.3);
    expect(materials[1].name).toBe("六氟磷酸锂（电池级）");
    expect(updated.template_id).toBe("electrolyte_preparation");
  });

  it("waits for the PATCH to resolve before leaving edit mode", async () => {
    let settle: ((ok: boolean) => void) | null = null;
    const onDecide = vi.fn().mockImplementation(
      () =>
        new Promise<boolean>((resolve) => {
          settle = resolve;
        }),
    );
    render(<ExperimentPlanCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑产物" }));
    fireEvent.change(screen.getByLabelText("实验方案标题"), {
      target: { value: "修订后的标题" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    expect(onDecide).toHaveBeenCalledOnce();
    expect(screen.getByLabelText("实验方案标题")).toHaveValue("修订后的标题");
    expect(screen.getByRole("button", { name: "取消编辑" })).toBeInTheDocument();

    await act(async () => settle?.(true));
    expect(screen.queryByLabelText("实验方案标题")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "确认产物" })).toBeInTheDocument();
  });

  it("keeps the draft and shows an error when saving the edit fails", async () => {
    const onDecide = vi.fn().mockResolvedValue(false);
    render(<ExperimentPlanCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑产物" }));
    fireEvent.change(screen.getByLabelText("实验方案标题"), {
      target: { value: "修订后的标题" },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    });
    expect(screen.getByRole("alert")).toHaveTextContent("保存失败，修改已保留，请重试");
    expect(screen.getByLabelText("实验方案标题")).toHaveValue("修订后的标题");
    expect(screen.getByRole("button", { name: "保存修改" })).toBeInTheDocument();
  });

  it("shows the server field error once and keeps the draft after an edit rejection", async () => {
    const onDecide = vi.fn().mockRejectedValue(
      new ApiError(400, "INVALID_INPUT", "ratio must be <= 1", null, {
        artifact_type: "experiment_plan",
        violations: [
          {
            artifact_type: "experiment_plan",
            path: "bill_of_materials[0].ratio",
            rule: "maximum",
            message: "ratio must be <= 1",
          },
        ],
      }),
    );
    render(<ExperimentPlanCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑产物" }));
    fireEvent.change(screen.getByLabelText("实验方案标题"), {
      target: { value: "修订后的标题" },
    });
    fireEvent.change(screen.getByLabelText("物料配比 1"), { target: { value: "0.3" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    });
    const alerts = screen.getAllByRole("alert");
    expect(alerts).toHaveLength(1);
    expect(alerts[0]).toHaveTextContent("保存失败，修改已保留");
    expect(alerts[0]).toHaveTextContent("bill_of_materials[0].ratio");
    expect(alerts[0]).toHaveTextContent("ratio must be <= 1");
    expect(screen.getByLabelText("实验方案标题")).toHaveValue("修订后的标题");
    expect(screen.getByLabelText("物料配比 1")).toHaveValue(0.3);
  });

  it("rejects negative durations and out-of-range ratios before saving", async () => {
    const onDecide = vi.fn().mockResolvedValue(true);
    render(<ExperimentPlanCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑产物" }));

    fireEvent.change(screen.getByLabelText("步骤耗时 1"), { target: { value: "-5" } });
    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    expect(screen.getByRole("alert")).toHaveTextContent("步骤耗时");
    expect(onDecide).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("步骤耗时 1"), { target: { value: "30" } });
    fireEvent.change(screen.getByLabelText("物料配比 1"), { target: { value: "1.2" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    });
    expect(screen.getByRole("alert")).toHaveTextContent("物料配比");
    expect(onDecide).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("物料配比 1"), { target: { value: "0.3" } });
    fireEvent.change(screen.getByLabelText("物料用量 1"), { target: { value: "-1" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    });
    expect(screen.getByRole("alert")).toHaveTextContent("物料用量");
    expect(onDecide).not.toHaveBeenCalled();
  });

  it("cancels editing without calling onDecide", () => {
    const onDecide = vi.fn();
    render(<ExperimentPlanCard artifact={artifact()} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole("button", { name: "编辑产物" }));
    fireEvent.click(screen.getByRole("button", { name: "取消编辑" }));
    expect(onDecide).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "确认产物" })).toBeInTheDocument();
  });

  it("exports Word and PDF and shows export progress and errors", () => {
    const onExport = vi.fn();
    const { rerender } = render(
      <ExperimentPlanCard artifact={artifact()} onExport={onExport} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "导出 Word" }));
    expect(onExport).toHaveBeenCalledWith("docx");
    fireEvent.click(screen.getByRole("button", { name: "导出 PDF" }));
    expect(onExport).toHaveBeenCalledWith("pdf");

    rerender(
      <ExperimentPlanCard artifact={artifact()} onExport={onExport} exporting="pdf" />,
    );
    expect(screen.getByRole("button", { name: "正在导出…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "导出 Word" })).toBeDisabled();

    rerender(
      <ExperimentPlanCard
        artifact={artifact()}
        onExport={onExport}
        exportError="导出失败，请重试"
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("导出失败，请重试");
  });

  it("hides actions and export for read-only, approved and rejected artifacts", () => {
    const { rerender } = render(
      <ExperimentPlanCard
        artifact={artifact({ status: "approved" })}
        onDecide={vi.fn()}
        onExport={vi.fn()}
      />,
    );
    expect(screen.getByText("已确认")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认产物" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "导出 Word" })).toBeInTheDocument();
    rerender(
      <ExperimentPlanCard
        artifact={artifact({ status: "rejected" })}
        onDecide={vi.fn()}
        onExport={vi.fn()}
      />,
    );
    expect(screen.getByText("已拒绝")).toBeInTheDocument();
    rerender(
      <ExperimentPlanCard artifact={artifact()} onDecide={vi.fn()} onExport={vi.fn()} readOnly />,
    );
    expect(screen.getByText("来自上级会话，只读")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认产物" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "导出 Word" })).not.toBeInTheDocument();
  });

  it("renders empty states when the payload has no sections, steps or materials", () => {
    render(
      <ExperimentPlanCard
        artifact={artifact({
          payload: { sections: [], steps: [], bill_of_materials: [] },
        })}
      />,
    );
    expect(screen.getByText("暂无章节")).toBeInTheDocument();
    expect(screen.getByText("暂无实验步骤")).toBeInTheDocument();
    expect(screen.getByText("暂无物料清单")).toBeInTheDocument();
  });
});

describe("MessageStream experiment plan", () => {
  it("renders experiment plan artifacts with decision and export wiring", () => {
    const onDecideArtifact = vi.fn();
    const onExportArtifact = vi.fn();
    render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        artifacts={[artifact()]}
        onDecideArtifact={onDecideArtifact}
        onExportArtifact={onExportArtifact}
      />,
    );
    expect(screen.getByText("实验方案：高镍三元电解液候选配方 A")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认产物" }));
    expect(onDecideArtifact).toHaveBeenCalledWith(
      expect.objectContaining({ id: "art-plan-1" }),
      "confirm",
      undefined,
    );
    fireEvent.click(screen.getByRole("button", { name: "导出 PDF" }));
    expect(onExportArtifact).toHaveBeenCalledWith(
      expect.objectContaining({ id: "art-plan-1" }),
      "pdf",
    );
  });

  it("disables artifact actions and exports when the session is read-only", () => {
    const onDecideArtifact = vi.fn();
    const onExportArtifact = vi.fn();
    render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        artifacts={[artifact()]}
        onDecideArtifact={onDecideArtifact}
        onExportArtifact={onExportArtifact}
        readOnly
      />,
    );
    expect(screen.queryByRole("button", { name: "确认产物" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "编辑产物" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "拒绝产物" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "导出 Word" })).not.toBeInTheDocument();
  });

  it("renders referenced experiment plans read-only", () => {
    render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        referencedArtifacts={[artifact({ status: "approved" })]}
      />,
    );
    expect(screen.getByText("来自上级会话，只读")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认产物" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "导出 Word" })).not.toBeInTheDocument();
  });
});
