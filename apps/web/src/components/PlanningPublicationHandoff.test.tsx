import { existsSync, readFileSync } from "node:fs";
import process from "node:process";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Artifact } from "@sextans/api-client";
import { artifactKindLabel, artifactValidationView } from "../domain";
import { ExperimentPlanningReportCard } from "./ExperimentPlanningReportCard";
import { MessageStream } from "./MessageStream";

interface PlanningHandoff {
  artifact: Record<string, unknown>;
  authoritative_card: Record<string, unknown> & {
    artifact_id: string;
    artifact_type: string;
    title: string;
    summary: string;
    refs: string[];
    revision: number;
    validation_state: string;
    payload: {
      goal: string;
      model_rationale: string;
      parameters?: Record<string, number>;
      quoted_metrics: Array<{ name: string; value: number; unit: string; [key: string]: unknown }>;
      objective_constraints?: Array<{ target: number; tolerance: number; [key: string]: unknown }>;
      sections?: Array<{ title: string; content: string; [key: string]: unknown }>;
      run_refs: Array<{ purpose: string; [key: string]: unknown }>;
    };
    validation: Record<string, unknown>;
  };
}

const DEFAULT_HANDOFF: PlanningHandoff = {
  artifact: {
    id: "019b0000-0000-7000-8000-00000000aa01",
    tenant_id: "019b0000-0000-7000-8000-000000000001",
    session_id: "019b0000-0000-7000-8000-000000000002",
    artifact_type: "experiment_planning_report",
    title: "实验规划报告：催化温度窗口验证",
    summary: "已核对正式求解结果的实验规划报告",
    status: "pending_review",
    revision: 1,
    validation_state: "verified",
    refs: [],
    supersedes_artifact_id: null,
    payload: {
      goal: "在催化温度 300.5 K 下提高目标产物收率并保持稳定区间",
      model_rationale: "基于当前会话正式数值求解结果拟合的热力学稳定模型。",
      parameters: { temp_k: 300.5 },
      quoted_metrics: [
        {
          name: "目标产物收率",
          metric_key: "yield_rate",
          value: 1.25,
          unit: "1",
          run_id: "run-1",
          tool_call_id: "tc-1",
        },
      ],
      run_refs: [
        {
          tool_call_id: "tc-1",
          run_id: "run-1",
          purpose: "提供目标产物收率的正式求解实测值",
        },
      ],
      objective_constraints: [
        { name: "目标产物收率下限", metric_key: "yield_rate", target: 1.2, tolerance: 0.1 },
      ],
      sections: [
        { key: "procedure", title: "后续实验安排", content: "在恒温条件下开展三组平行验证实验。" },
      ],
    },
    validation_report: {
      validation_id: "val-default-1",
      domain: "experiment_planning_report",
      status: "passed",
      passed: true,
      scope: { domain: "实验规划报告", limitations: ["核验不证明模型物理假设本身正确"] },
      warnings: [],
    },
  },
  authoritative_card: {
    artifact_id: "019b0000-0000-7000-8000-00000000aa01",
    artifact_type: "experiment_planning_report",
    title: "实验规划报告：催化温度窗口验证",
    summary: "已核对正式求解结果的实验规划报告",
    refs: [],
    revision: 1,
    validation_state: "verified",
    payload: {
      goal: "在催化温度 300.5 K 下提高目标产物收率并保持稳定区间",
      model_rationale: "基于当前会话正式数值求解结果拟合的热力学稳定模型。",
      parameters: { temp_k: 300.5 },
      quoted_metrics: [
        {
          name: "目标产物收率",
          metric_key: "yield_rate",
          value: 1.25,
          unit: "1",
          run_id: "run-1",
          tool_call_id: "tc-1",
        },
      ],
      run_refs: [
        {
          tool_call_id: "tc-1",
          run_id: "run-1",
          purpose: "提供目标产物收率的正式求解实测值",
        },
      ],
      objective_constraints: [
        { name: "目标产物收率下限", metric_key: "yield_rate", target: 1.2, tolerance: 0.1 },
      ],
      sections: [
        { key: "procedure", title: "后续实验安排", content: "在恒温条件下开展三组平行验证实验。" },
      ],
    },
    validation: {
      validation_id: "val-default-1",
      domain: "experiment_planning_report",
      status: "passed",
      passed: true,
      scope: { domain: "实验规划报告", limitations: ["核验不证明模型物理假设本身正确"] },
      warnings: [],
    },
  },
};

function loadHandoff(): PlanningHandoff {
  const file = process.env.PLANNING_ARTIFACT_JSON;
  if (file && existsSync(file)) {
    return JSON.parse(readFileSync(file, "utf-8")) as PlanningHandoff;
  }
  return DEFAULT_HANDOFF;
}

const FORBIDDEN_VISIBLE = ["MCP", "planning", "numerics", "solve_model", "Bash"];

describe("Planning publication E2E handoff into workbench card", () => {
  it("serialized session.artifact fields equal the authoritative card field by field", () => {
    const { artifact, authoritative_card: card } = loadHandoff();
    expect(artifact.id).toBe(card.artifact_id);
    expect(artifact.artifact_type).toBe(card.artifact_type);
    expect(artifact.title).toBe(card.title);
    expect(artifact.summary).toBe(card.summary);
    expect(artifact.payload).toEqual(card.payload);
    expect(artifact.refs).toEqual(card.refs);
    expect(artifact.revision).toBe(card.revision);
    expect(artifact.validation_state).toBe(card.validation_state);
    expect(artifact.validation_report).toEqual(card.validation);
  });

  it("renders every authoritative card section and metric in the native card without edit", () => {
    const { artifact, authoritative_card: card } = loadHandoff();
    const model = artifact as unknown as Artifact;
    const onDecide = vi.fn();
    const onExport = vi.fn();
    const { container } = render(
      <ExperimentPlanningReportCard
        artifact={model}
        onDecide={onDecide}
        onExport={onExport}
      />,
    );

    expect(artifactKindLabel(model.artifact_type)).toBe("实验规划报告");
    const text = container.textContent ?? "";
    expect(text).toContain(card.payload.goal);
    expect(text).toContain(card.payload.model_rationale);
    for (const value of Object.values(card.payload.parameters ?? {})) {
      expect(text).toContain(String(value));
    }
    for (const metric of card.payload.quoted_metrics) {
      expect(text).toContain(metric.name);
      expect(text).toContain(String(metric.value));
      expect(text).toContain(metric.unit);
    }
    for (const constraint of card.payload.objective_constraints ?? []) {
      expect(text).toContain(String(constraint.target));
      expect(text).toContain(String(constraint.tolerance));
    }
    for (const section of card.payload.sections ?? []) {
      expect(text).toContain(section.title);
      expect(text).toContain(section.content);
    }
    for (const ref of card.payload.run_refs) {
      expect(text).toContain(ref.purpose);
    }
    const view = artifactValidationView(model);
    expect(view).not.toBeNull();
    expect(text).toContain(view?.statusLabel);
    for (const limitation of view?.limitations ?? []) {
      expect(text).toContain(limitation);
    }

    expect(screen.queryByRole("button", { name: "编辑产物" })).not.toBeInTheDocument();
    expect(container.querySelector("input, textarea")).toBeNull();
    for (const forbidden of FORBIDDEN_VISIBLE) {
      expect(text).not.toContain(forbidden);
    }

    fireEvent.click(screen.getByRole("button", { name: "确认产物" }));
    expect(onDecide).toHaveBeenCalledWith("confirm", undefined);
  });

  it("renders the persisted artifact inside MessageStream with confirm and export wiring", () => {
    const { artifact } = loadHandoff();
    const model = artifact as unknown as Artifact;
    const onDecideArtifact = vi.fn();
    const onExportArtifact = vi.fn();
    render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        artifacts={[model]}
        onDecideArtifact={onDecideArtifact}
        onExportArtifact={onExportArtifact}
      />,
    );
    expect(screen.getByText("实验规划报告")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "编辑产物" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认产物" }));
    expect(onDecideArtifact).toHaveBeenCalledWith(
      expect.objectContaining({ id: model.id }),
      "confirm",
      undefined,
    );
    fireEvent.click(screen.getByRole("button", { name: "导出 PDF" }));
    expect(onExportArtifact).toHaveBeenCalledWith(
      expect.objectContaining({ id: model.id }),
      "pdf",
    );
  });
});
