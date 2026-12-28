import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Artifact } from "@sextans/api-client";
import { artifactKindLabel } from "../domain";
import { ExperimentPlanningReportCard } from "./ExperimentPlanningReportCard";
import { MessageStream } from "./MessageStream";

function reportArtifact(overrides: Partial<Artifact> = {}): Artifact {
  return {
    id: "art-report-1",
    tenant_id: "t1",
    session_id: "s1",
    artifact_type: "experiment_planning_report",
    title: "催化吸附自由能实验规划",
    summary: "已核对正式求解记录并附带一条提示的实验规划报告",
    status: "pending_review",
    revision: 1,
    validation_state: "verified",
    payload: {
      goal: "优化目标催化吸附自由能接近 4.2 eV",
      model_rationale: "基于当前会话正式数值求解结果建立的显式位点吸附模型。",
      parameters: { temperature_c: 25, "反应物浓度": 0.05 },
      quoted_metrics: [
        {
          name: "吸附自由能",
          metric_key: "ads_gibbs",
          value: 4.21,
          unit: "eV",
          run_id: "run-1001",
          tool_call_id: "tc-solve-1001",
        },
      ],
      run_refs: [
        {
          tool_call_id: "tc-solve-1001",
          run_id: "run-1001",
          purpose: "提供目标吸附自由能的正式求解实测值",
        },
      ],
      objective_constraints: [
        {
          name: "目标吸附自由能",
          metric_key: "ads_gibbs",
          target: 4.2,
          tolerance: 0.1,
        },
      ],
      sections: [
        {
          key: "s1",
          title: "研究背景与假设",
          content: "围绕用户给定的吸附自由能目标开展模型验证。",
        },
        {
          key: "s2",
          title: "实验安排建议",
          content: "在恒温条件下开展三组平行实验并复核结果。",
        },
      ],
    },
    validation_report: {
      validation_id: "val-1",
      artifact_id: "art-report-1",
      domain: "experiment_planning_report",
      status: "passed_with_warnings",
      passed: true,
      scope: {
        domain: "实验规划报告",
        covered: ["引用记录来自当前会话正式数值求解"],
        limitations: ["核验不证明模型物理假设本身完全正确"],
      },
      input: {},
      input_hash: "sha256:abc",
      rule_set_version: "experiment-planning.evaluator-v1",
      implementation_version: "experiment-planning.policy-v1",
      warnings: [
        {
          code: "extra_check",
          kind: "warning",
          message: "建议核对表面覆盖度后再放大实验规模",
          input_ref: "goal",
        },
      ],
    },
    ...overrides,
  } as Artifact;
}

const FORBIDDEN_UI_STRINGS = [
  "MCP",
  "planning",
  "numerics",
  "solve_model",
  "Bash",
  "Agent",
  "Skill",
  "experiment-planning.evaluator-v1",
  "ads_gibbs",
];

describe("ExperimentPlanningReportCard", () => {
  it("exposes the Chinese artifact kind label", () => {
    expect(artifactKindLabel("experiment_planning_report")).toBe("实验规划报告");
  });

  it("renders all Chinese sections, metrics comparison, warnings and collapsible sources", () => {
    const { container } = render(<ExperimentPlanningReportCard artifact={reportArtifact()} />);
    expect(screen.getByText("实验规划报告")).toBeInTheDocument();
    expect(screen.getByText("待确认")).toBeInTheDocument();
    expect(screen.getByText(/优化目标催化吸附自由能接近 4\.2 eV/)).toBeInTheDocument();
    expect(screen.getByText("基于当前会话正式数值求解结果建立的显式位点吸附模型。")).toBeInTheDocument();

    expect(screen.getByText("目标")).toBeInTheDocument();
    expect(screen.getByText("模型依据")).toBeInTheDocument();
    expect(screen.getByText("参数表")).toBeInTheDocument();
    expect(screen.getByText("温度（℃）")).toBeInTheDocument();
    expect(screen.getByText("25")).toBeInTheDocument();
    expect(screen.getByText("反应物浓度")).toBeInTheDocument();

    expect(screen.getByText("指标与目标约束")).toBeInTheDocument();
    expect(screen.getByText("吸附自由能")).toBeInTheDocument();
    expect(screen.getByText("4.21")).toBeInTheDocument();
    expect(screen.getByText("eV")).toBeInTheDocument();
    expect(screen.getByText("4.2")).toBeInTheDocument();
    expect(screen.getByText("0.1")).toBeInTheDocument();

    expect(screen.getByText("研究背景与假设")).toBeInTheDocument();
    expect(screen.getByText("围绕用户给定的吸附自由能目标开展模型验证。")).toBeInTheDocument();
    expect(screen.getByText("实验安排建议")).toBeInTheDocument();

    expect(screen.getByText("带警告通过")).toBeInTheDocument();
    expect(screen.getByText(/建议核对表面覆盖度后再放大实验规模/)).toBeInTheDocument();
    expect(screen.getByText(/核验不证明模型物理假设本身完全正确/)).toBeInTheDocument();
    expect(screen.getByText("来源证据")).toBeInTheDocument();
    expect(screen.getByText(/提供目标吸附自由能的正式求解实测值/)).toBeInTheDocument();

    expect(screen.queryByRole("button", { name: "编辑产物" })).not.toBeInTheDocument();
    expect(container.querySelector("input, textarea")).toBeNull();
    for (const forbidden of FORBIDDEN_UI_STRINGS) {
      expect(container.textContent ?? "").not.toContain(forbidden);
    }
  });

  it("wires confirm, reject and docx/pdf export callbacks and shows export progress", () => {
    const onDecide = vi.fn();
    const onExport = vi.fn();
    render(
      <ExperimentPlanningReportCard
        artifact={reportArtifact()}
        onDecide={onDecide}
        onExport={onExport}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "确认产物" }));
    expect(onDecide).toHaveBeenCalledWith("confirm", undefined);
    fireEvent.click(screen.getByRole("button", { name: "拒绝产物" }));
    expect(onDecide).toHaveBeenCalledWith("reject", undefined);
    fireEvent.click(screen.getByRole("button", { name: "导出 Word" }));
    expect(onExport).toHaveBeenCalledWith("docx");
    fireEvent.click(screen.getByRole("button", { name: "导出 PDF" }));
    expect(onExport).toHaveBeenCalledWith("pdf");
  });

  it("respects readOnly and exporting states without offering edit", () => {
    const onExport = vi.fn();
    const { rerender } = render(
      <ExperimentPlanningReportCard
        artifact={reportArtifact({ status: "approved" })}
        onExport={onExport}
        exporting="pdf"
      />,
    );
    expect(screen.queryByRole("button", { name: "确认产物" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "编辑产物" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "正在导出…" })).toBeDisabled();

    rerender(
      <ExperimentPlanningReportCard artifact={reportArtifact()} readOnly onExport={onExport} />,
    );
    expect(screen.queryByRole("button", { name: "确认产物" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "拒绝产物" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "导出 Word" })).not.toBeInTheDocument();
    expect(screen.getByText("来自上级会话，只读")).toBeInTheDocument();
  });
});

describe("MessageStream planning report integration", () => {
  it("renders native report card with decision and export wiring", () => {
    const onDecideArtifact = vi.fn();
    const onExportArtifact = vi.fn();
    render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        artifacts={[reportArtifact()]}
        onDecideArtifact={onDecideArtifact}
        onExportArtifact={onExportArtifact}
      />,
    );
    expect(screen.getByText("实验规划报告")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "编辑产物" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认产物" }));
    expect(onDecideArtifact).toHaveBeenCalledWith(
      expect.objectContaining({ id: "art-report-1" }),
      "confirm",
      undefined,
    );
    fireEvent.click(screen.getByRole("button", { name: "导出 PDF" }));
    expect(onExportArtifact).toHaveBeenCalledWith(
      expect.objectContaining({ id: "art-report-1" }),
      "pdf",
    );
  });

  it("renders referenced planning reports read-only without edit button", () => {
    render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        referencedArtifacts={[reportArtifact()]}
      />,
    );
    expect(screen.getByText("实验规划报告")).toBeInTheDocument();
    expect(screen.getByText("来自上级会话，只读")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认产物" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "编辑产物" })).not.toBeInTheDocument();
  });
});
