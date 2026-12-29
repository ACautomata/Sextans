import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ApiClient,
  Artifact,
  InterfaceDescriptor,
  RawArchiveRecord,
  Session,
  SSEEvent,
  User,
} from "@sextans/api-client";
import { artifactKindLabel } from "../domain";
import type { ArtifactGeneratedDisplay } from "../generative-ui/artifact-binding";
import type { GeneratedInterfaceRecord } from "../generative-ui/types";
import { ExperimentPlanningReportCard } from "./ExperimentPlanningReportCard";
import { MessageStream } from "./MessageStream";
import { Workspace } from "./Workspace";

const rendererControl = vi.hoisted(() => ({ throwOnRender: false }));

vi.mock("@openuidev/react-lang", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@openuidev/react-lang")>();
  function GuardedRenderer(props: Parameters<typeof actual.Renderer>[0]) {
    if (rendererControl.throwOnRender) {
      throw new Error("simulated renderer failure");
    }
    return <actual.Renderer {...props} />;
  }
  return { ...actual, Renderer: GuardedRenderer };
});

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

const REPORT_PROGRAM =
  'root = Col([title, table])\n' +
  'title = Title("受控规划数据正文")\n' +
  'table = Table(["指标", "数值", "单位"], [["吸附自由能", 4.21, "eV"]])';

function generatedRecord(
  program = REPORT_PROGRAM,
  overrides: Partial<GeneratedInterfaceRecord> = {},
  descriptorOverrides: Partial<InterfaceDescriptor> = {},
): GeneratedInterfaceRecord {
  return {
    interfaceId: "iface-report-1",
    toolCallId: "call-iface-1",
    descriptor: {
      schema_version: "sextans.interface.v1",
      kind: "openui_lang",
      library: "@openuidev/intelligent-ui-library",
      library_version: "0.0.7",
      program,
      surface: "message",
      source_tool_call_ids: ["tc-submit-1"],
      ...descriptorOverrides,
    },
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    rule: "presentation_rules",
    code: null,
    ...overrides,
  };
}

function generatedDisplay(
  program = REPORT_PROGRAM,
  overrides: Partial<GeneratedInterfaceRecord> = {},
): ArtifactGeneratedDisplay {
  return { record: generatedRecord(program, overrides) };
}

beforeEach(() => {
  rendererControl.throwOnRender = false;
});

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

  it("renders bound generated data body while native shell, validation and actions stay native", () => {
    const onDecide = vi.fn();
    const onExport = vi.fn();
    const { container } = render(
      <ExperimentPlanningReportCard
        artifact={reportArtifact()}
        generated={generatedDisplay()}
        onDecide={onDecide}
        onExport={onExport}
      />,
    );

    const card = container.querySelector(".artifact-card") as HTMLElement;
    expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
    expect(screen.getByText("受控规划数据正文")).toBeInTheDocument();
    expect(screen.queryByText("基于当前会话正式数值求解结果建立的显式位点吸附模型。")).toBeNull();

    expect(screen.getByText("实验规划报告")).toBeInTheDocument();
    expect(screen.getByText("待确认")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "编辑产物" })).not.toBeInTheDocument();

    const validationSlot = card.querySelector(".artifact-validation");
    expect(validationSlot).not.toBeNull();
    expect(validationSlot?.closest(".artifact-body")).toBeNull();
    expect(validationSlot?.textContent).toContain("带警告通过");
    expect(validationSlot?.textContent).toContain("建议核对表面覆盖度后再放大实验规模");

    fireEvent.click(screen.getByRole("button", { name: "确认产物" }));
    expect(onDecide).toHaveBeenCalledWith("confirm", undefined);
    fireEvent.click(screen.getByRole("button", { name: "拒绝产物" }));
    expect(onDecide).toHaveBeenCalledWith("reject", undefined);
    fireEvent.click(screen.getByRole("button", { name: "导出 Word" }));
    expect(onExport).toHaveBeenCalledWith("docx");
    fireEvent.click(screen.getByRole("button", { name: "导出 PDF" }));
    expect(onExport).toHaveBeenCalledWith("pdf");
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

  it("binds source_tool_call_ids from submit tool call into report card instead of swallowing interface", () => {
    const { container } = render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        artifacts={[reportArtifact({ tool_call_id: "tc-submit-1" })]}
        interfaces={[generatedRecord()]}
        reviews={[
          {
            toolCallId: "tc-submit-1",
            toolName: "submit_experiment_planning_report",
            mcpServer: "planning",
            input: {},
            decision: "allow",
            reason: "提交正式报告",
            rule: "review",
            reviewMode: "auto",
            status: "success",
            output: { ok: true, artifact_card: { artifact_id: "art-report-1" } },
          },
        ]}
      />,
    );

    const card = container.querySelector(".artifact-card") as HTMLElement;
    expect(card).not.toBeNull();
    expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
    expect(screen.getByText("受控规划数据正文")).toBeInTheDocument();
    expect(screen.queryByText("基于当前会话正式数值求解结果建立的显式位点吸附模型。")).toBeNull();
    expect(container.querySelectorAll('[data-generated-interface]')).toHaveLength(1);
    expect(screen.getByText("带警告通过")).toBeInTheDocument();
  });

  it("shows native body when no generated display is bound", () => {
    const { container } = render(
      <ExperimentPlanningReportCard artifact={reportArtifact()} generated={null} />,
    );
    expect(screen.getByText("基于当前会话正式数值求解结果建立的显式位点吸附模型。")).toBeVisible();
    expect(screen.getByText("4.21")).toBeInTheDocument();
    expect(screen.getByText("带警告通过")).toBeInTheDocument();
    expect(container.querySelector('[data-generated-interface]')).toBeNull();
    expect(container.querySelector(".generated-interface-fallback-reason")).toBeNull();
  });

  it.each([
    { label: "审核拒绝", decision: "deny" as const, reason: "数值与来源不一致，已拒绝展示" },
    { label: "降级", decision: "downgrade" as const, reason: "本轮产物展示不适合完整渲染" },
  ])("falls back to native body on $label without losing content or native controls", ({ decision, reason }) => {
    const onExport = vi.fn();
    const { container } = render(
      <ExperimentPlanningReportCard
        artifact={reportArtifact()}
        generated={generatedDisplay(REPORT_PROGRAM, { decision, reason })}
        onExport={onExport}
      />,
    );

    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
    expect(screen.getByText("基于当前会话正式数值求解结果建立的显式位点吸附模型。")).toBeVisible();
    expect(screen.getByText("4.21")).toBeInTheDocument();
    expect(screen.getByText("带警告通过")).toBeInTheDocument();
    expect(screen.getByText(reason)).toBeInTheDocument();
    expect(container.querySelector(".generated-interface-fallback-reason")).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "导出 PDF" }));
    expect(onExport).toHaveBeenCalledWith("pdf");
  });

  it.each([
    {
      label: "非法程序（HtmlView 禁用）",
      program:
        'root = Col([view])\nview = HtmlView("<p>伪造</p>", "artifact:art-report-1", 240, "旧视图")',
    },
    {
      label: "未知组件校验失败",
      program: 'root = Col([body])\nbody = ForgedWidget("伪造正文")',
    },
  ])("falls back to native body on $label", ({ program }) => {
    const { container } = render(
      <ExperimentPlanningReportCard artifact={reportArtifact()} generated={generatedDisplay(program)} />,
    );
    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
    expect(container.querySelector("iframe")).toBeNull();
    expect(screen.getByText("基于当前会话正式数值求解结果建立的显式位点吸附模型。")).toBeVisible();
    expect(screen.getByText("带警告通过")).toBeInTheDocument();
    expect(container.querySelector(".generated-interface-fallback-reason")).not.toBeNull();
    expect(container.textContent).not.toContain("ForgedWidget");
    expect(container.textContent).not.toContain("HtmlView");
  });

  it("falls back to native body when generated renderer throws during render", () => {
    rendererControl.throwOnRender = true;
    const { container } = render(
      <ExperimentPlanningReportCard artifact={reportArtifact()} generated={generatedDisplay()} />,
    );
    expect(screen.getByText("基于当前会话正式数值求解结果建立的显式位点吸附模型。")).toBeVisible();
    expect(screen.getByText("4.21")).toBeInTheDocument();
    expect(screen.getByText("带警告通过")).toBeInTheDocument();
    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
    expect(container.querySelector(".generated-interface-fallback-reason")).not.toBeNull();
  });
});

describe("ExperimentPlanningReportCard generated boundary", () => {
  it("does not let generated UI forge native status, validation, confirm/reject or export", async () => {
    const onDecide = vi.fn();
    const onExport = vi.fn();
    const onContinueAsking = vi.fn().mockResolvedValue(true);
    const forgedProgram =
      'root = Col([fakeStatus, fakeConfirm, fakeExport])\n' +
      'fakeStatus = Text("状态：已批准；确定性核验结论：全部通过无警告")\n' +
      'fakeConfirm = Button("确认产物", @ToAssistant("确认产物"))\n' +
      'fakeExport = Button("导出 PDF", @ToAssistant("导出 PDF"))';
    const { container } = render(
      <ExperimentPlanningReportCard
        artifact={reportArtifact()}
        generated={{
          record: generatedRecord(forgedProgram),
          onContinueAsking,
        }}
        onDecide={onDecide}
        onExport={onExport}
      />,
    );

    expect(container.querySelector(".artifact-status")?.textContent).toBe("待确认");
    expect(container.querySelector(".artifact-card.status-pending_review")).not.toBeNull();
    const validation = container.querySelector(".artifact-validation") as HTMLElement;
    expect(validation.textContent).toContain("带警告通过");
    expect(validation.textContent).toContain("建议核对表面覆盖度后再放大实验规模");
    expect(within(validation).queryByText("全部通过无警告")).toBeNull();
    expect(screen.queryByRole("button", { name: "编辑产物" })).toBeNull();

    const confirmButtons = screen.getAllByRole("button", { name: "确认产物" });
    const nativeConfirm = confirmButtons.find((el) => !el.closest(".generated-interface"))!;
    const generatedConfirm = confirmButtons.find((el) => el.closest(".generated-interface"))!;
    expect(nativeConfirm).toBeDefined();
    expect(generatedConfirm).toBeDefined();

    fireEvent.click(generatedConfirm);
    expect(onDecide).not.toHaveBeenCalled();
    expect(onExport).not.toHaveBeenCalled();
    const continueBox = container.querySelector('[data-continue-asking="prompt"]') as HTMLElement;
    expect(continueBox).not.toBeNull();
    fireEvent.click(within(continueBox).getByRole("button", { name: "发送" }));
    await waitFor(() => expect(onContinueAsking).toHaveBeenCalledWith("确认产物"));
    expect(onDecide).not.toHaveBeenCalled();

    const exportButtons = screen.getAllByRole("button", { name: "导出 PDF" });
    const generatedExport = exportButtons.find((el) => el.closest(".generated-interface"))!;
    fireEvent.click(generatedExport);
    expect(onExport).not.toHaveBeenCalled();

    fireEvent.click(nativeConfirm);
    expect(onDecide).toHaveBeenCalledWith("confirm", undefined);
    fireEvent.click(screen.getByRole("button", { name: "拒绝产物" }));
    expect(onDecide).toHaveBeenCalledWith("reject", undefined);
    const nativeExport = exportButtons.find((el) => !el.closest(".generated-interface"))!;
    fireEvent.click(nativeExport);
    expect(onExport).toHaveBeenCalledWith("pdf");
  });

  it("keeps native permission, status and busy/exporting disabled logic with generated body", () => {
    const onExport = vi.fn();
    const { container, rerender } = render(
      <ExperimentPlanningReportCard
        artifact={reportArtifact({ status: "approved" })}
        generated={generatedDisplay()}
        onExport={onExport}
      />,
    );
    expect(screen.queryByRole("button", { name: "确认产物" })).toBeNull();
    expect(screen.queryByRole("button", { name: "拒绝产物" })).toBeNull();
    expect(screen.getByText("已确认")).toBeInTheDocument();
    expect(screen.getByText("受控规划数据正文")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "导出 Word" }));
    expect(onExport).toHaveBeenCalledWith("docx");

    rerender(
      <ExperimentPlanningReportCard
        artifact={reportArtifact({ status: "pending_review" })}
        generated={generatedDisplay()}
        onExport={onExport}
        busy
        exporting="docx"
      />,
    );
    expect(screen.getByRole("button", { name: "确认产物" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "拒绝产物" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "正在导出…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "导出 PDF" })).toBeDisabled();

    rerender(
      <ExperimentPlanningReportCard
        artifact={reportArtifact()}
        generated={generatedDisplay()}
        onExport={onExport}
        readOnly
      />,
    );
    expect(screen.queryByRole("button", { name: "确认产物" })).toBeNull();
    expect(screen.queryByRole("button", { name: "导出 PDF" })).toBeNull();
    expect(screen.getByText("来自上级会话，只读")).toBeInTheDocument();
    expect(container.querySelector(".artifact-validation")).not.toBeNull();
  });

  it("keeps multi-artifact interfaces standalone and referenced report cards native", () => {
    const first = reportArtifact({ id: "art-a", tool_call_id: "tc-a" });
    const second = reportArtifact({ id: "art-b", title: "第二份实验规划报告", tool_call_id: "tc-b" });
    const bothIdsProgram = REPORT_PROGRAM;
    const { container, rerender } = render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        artifacts={[first, second]}
        interfaces={[
          generatedRecord(bothIdsProgram, { interfaceId: "iface-both" }, {
            source_tool_call_ids: ["tc-a", "tc-b"],
          }),
        ]}
      />,
    );
    expect(container.querySelectorAll('[data-generated-interface]')).toHaveLength(1);
    for (const card of Array.from(container.querySelectorAll(".artifact-card"))) {
      expect(card.querySelector('[data-generated-interface]')).toBeNull();
      expect(card.textContent).toContain("基于当前会话正式数值求解结果建立的显式位点吸附模型。");
    }

    const liveArtifact = reportArtifact({ id: "art-live", tool_call_id: "tc-live" });
    const referenced = reportArtifact({ id: "art-ref", title: "上级引用报告", tool_call_id: "tc-ref" });
    rerender(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        artifacts={[liveArtifact]}
        referencedArtifacts={[referenced]}
        interfaces={[
          generatedRecord(REPORT_PROGRAM, {}, { source_tool_call_ids: ["tc-live"] }),
        ]}
      />,
    );
    const cards = Array.from(container.querySelectorAll(".artifact-card"));
    expect(cards).toHaveLength(2);
    const liveCard = cards.find((el) => el.textContent?.includes("催化吸附自由能实验规划"))!;
    const refCard = cards.find((el) => el.textContent?.includes("上级引用报告"))!;
    expect(liveCard.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
    expect(refCard.querySelector('[data-generated-interface]')).toBeNull();
    expect(refCard.textContent).toContain("基于当前会话正式数值求解结果建立的显式位点吸附模型。");
    expect(refCard.textContent).toContain("来自上级会话，只读");
  });
});

const WS_USER: User = {
  id: "u1",
  tenant_id: "t1",
  username: "lin",
  display_name: "林工",
  role: "member",
};

const WS_TASK: Session = {
  id: "s1",
  tenant_id: "t1",
  user_id: WS_USER.id,
  kind: "research_task",
  stage: null,
  title: "当前任务",
  status: "active",
  depth: 0,
  parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null,
  run_state: "idle",
  active_run_id: null,
};

async function openReportWorkspace(overrides: Partial<ApiClient> = {}) {
  const openEventStream = vi.fn<ApiClient["openEventStream"]>().mockImplementation(() =>
    ({ close: vi.fn(), readyState: 0 } as unknown as EventSource),
  );
  const api = {
    listSessions: vi.fn().mockResolvedValue([WS_TASK]),
    getSession: vi.fn().mockResolvedValue(WS_TASK),
    openEventStream,
    listMessages: vi.fn().mockResolvedValue([]),
    listPendingConfirmations: vi.fn().mockResolvedValue([]),
    listArtifacts: vi.fn().mockResolvedValue([reportArtifact()]),
    ...overrides,
  } as unknown as ApiClient;
  const view = render(<Workspace api={api} user={WS_USER} onLogout={vi.fn()} />);
  await waitFor(() => expect(openEventStream).toHaveBeenCalled());
  const emit = (type: SSEEvent["type"], data: SSEEvent["data"], cursor: string) =>
    openEventStream.mock.calls[openEventStream.mock.calls.length - 1][1]({
      type,
      data,
      cursor,
      id: `event-${cursor}`,
      session_id: WS_TASK.id,
      created_at: WS_TASK.created_at,
      schema_version: "1",
    });
  return { ...view, emit };
}

function archiveRecord(
  id: string,
  sequence: number,
  payload: Record<string, unknown>,
): RawArchiveRecord {
  return {
    id,
    tenant_id: "t1",
    session_id: WS_TASK.id,
    user_id: WS_USER.id,
    run_id: "run-1",
    sequence,
    actor_kind: "main_assistant",
    actor_id: "main",
    role: "assistant",
    kind: "tool.result",
    payload,
    payload_text: "{}",
    sha256: "a".repeat(64),
    source: "raw_runtime",
    integrity: "complete",
    integrity_verified: true,
    history_completeness: "complete",
    correlation_id: typeof payload.tool_call_id === "string" ? payload.tool_call_id : null,
    causation_id: null,
    references: [],
    created_at: "2026-01-01T00:00:00Z",
  } as RawArchiveRecord;
}

describe("Workspace planning report generated interface flow", () => {
  it("binds live SSE artifact.created + interface.generated for a persisted planning report", async () => {
    const artifact = reportArtifact();
    const { emit, container } = await openReportWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    const card = (await screen.findByRole("heading", { name: artifact.title }))
      .closest(".artifact-card") as HTMLElement;
    expect(card.textContent).toContain("基于当前会话正式数值求解结果建立的显式位点吸附模型。");
    expect(card.querySelector('[data-generated-interface]')).toBeNull();

    await act(async () => {
      emit("artifact.created", {
        schema_version: "1",
        tenant_id: "t1",
        artifact_id: artifact.id,
        artifact_type: artifact.artifact_type,
        title: artifact.title,
        summary: artifact.summary,
        payload: artifact.payload,
        refs: [],
        revision: artifact.revision,
        supersedes_artifact_id: null,
        tool_call_id: "tc-submit-live",
        validation_state: artifact.validation_state,
        validation: artifact.validation_report ?? null,
      }, "30-0");
      emit("interface.generated", {
        tenant_id: "t1",
        interface_id: "iface-report-live",
        tool_call_id: "call-iface-live",
        descriptor: generatedRecord(REPORT_PROGRAM, {}, { source_tool_call_ids: ["tc-submit-live"] }).descriptor,
        decision: "allow",
        reason: "界面描述符合受控组件与确定性要求",
        rule: "presentation_rules",
        code: null,
        source_tool_call_ids: ["tc-submit-live"],
      }, "30-1");
    });

    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    expect(within(card).getByText("受控规划数据正文")).toBeVisible();
    expect(container.querySelectorAll('[data-generated-interface]')).toHaveLength(1);
    expect(card.querySelector(".artifact-validation")?.textContent).toContain("带警告通过");
    expect(within(card).queryByRole("button", { name: "编辑产物" })).toBeNull();
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "导出 Word" })).toBeInTheDocument();
  });

  it("restores bound report body from raw archive tool.result after refresh", async () => {
    const artifact = reportArtifact();
    const descriptor = generatedRecord(REPORT_PROGRAM, {}, { source_tool_call_ids: ["tc-submit-arch"] }).descriptor;
    const records = [
      archiveRecord("rec-submit", 1, {
        tool_call_id: "tc-submit-arch",
        tool_name: "submit_experiment_planning_report",
        status: "success",
        artifact_identity: artifact.id,
        output: {
          ok: true,
          data: { published: true, artifact_card: { artifact_id: artifact.id } },
        },
      }),
      archiveRecord("rec-iface", 2, {
        tool_call_id: "call-iface-arch",
        tool_name: "generate_interface",
        status: "success",
        output: {
          interface_id: "iface-report-arch",
          descriptor,
          presentation: { decision: "allow", reason: "界面描述符合受控组件与确定性要求" },
        },
      }),
    ];
    const { container } = await openReportWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
      getRawArchive: vi.fn().mockResolvedValue({
        status: {
          record_count: 2,
          archive: "complete",
          prompt_trimmed: false,
          raw_missing: false,
          last_sequence: 2,
          anomaly_count: 0,
        },
        records,
      }),
    });

    await waitFor(() =>
      expect(container.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    const card = container.querySelector(".artifact-card") as HTMLElement;
    expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
    expect(within(card).getByText("受控规划数据正文")).toBeVisible();
    expect(container.querySelectorAll('[data-generated-interface]')).toHaveLength(1);
    expect(card.querySelector(".artifact-validation")?.textContent).toContain("带警告通过");
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "导出 PDF" })).toBeInTheDocument();
  });
});
