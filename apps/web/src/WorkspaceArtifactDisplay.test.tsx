import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ApiClient,
  Artifact,
  InterfaceDescriptor,
  RawArchiveRecord,
  RawArchiveStatus,
  Session,
  SSEEvent,
  User,
} from "@sextans/api-client";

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

import { Workspace } from "./components/Workspace";

const user: User = {
  id: "u1", tenant_id: "t1", username: "lin", display_name: "林工", role: "member",
};

const task: Session = {
  id: "s1", tenant_id: "t1", user_id: user.id, kind: "research_task", stage: null,
  title: "当前任务", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null, run_state: "idle", active_run_id: null,
};

const REPORT = {
  status: "passed",
  scope: { covered: ["ratio.sum"], limitations: ["仅通过当前编码规则"] },
  violations: [],
  warnings: [],
  indeterminate: [],
};

function moleculeArtifact(overrides: Partial<Artifact> = {}): Artifact {
  return {
    id: "art-1",
    tenant_id: "t1",
    session_id: "s1",
    artifact_type: "molecule_candidates",
    title: "候选分子（2 个）",
    summary: "已按 HOMO 能级排序",
    payload: {
      candidates: [
        {
          molecule_id: "M-001",
          name: "1,3-丙烷磺酸内酯",
          smiles: "O=S1(=O)CCCO1",
          rank: 1,
          score: 1.5,
          properties: { homo_ev: -6.8 },
          rationale: "成膜性能好",
        },
        {
          molecule_id: "M-002",
          name: "碳酸亚乙烯酯",
          smiles: "C1COC(=O)O1",
          rank: 2,
          score: 0.31,
          properties: { homo_ev: -7.3 },
          rationale: "常用成膜添加剂",
        },
      ],
    },
    status: "pending_review",
    created_at: "2026-01-01T00:00:00Z",
    refs: ["art-1", "literature-1"],
    revision: 1,
    validation_state: "verified",
    validation_report: REPORT,
    ...overrides,
  };
}

function formulationArtifact(overrides: Partial<Artifact> = {}): Artifact {
  return {
    id: "form-1",
    tenant_id: "t1",
    session_id: "s1",
    artifact_type: "formulation_candidates",
    title: "候选配方（1 个）",
    summary: "通过 2 条规则校验",
    payload: {
      candidates: [
        {
          name: "低阻配方 A",
          components: [
            { name: "LiPF6", role: "salt", ratio: 0.12 },
            { name: "EC", role: "solvent", ratio: 0.88 },
          ],
          process_params: { temperature_c: 45 },
          validation_report: { passed: true, rules_checked: 2, errors: 0, warnings: 0, findings: [] },
          rationale: "离子电导率更优",
        },
      ],
    },
    status: "pending_review",
    created_at: "2026-01-01T00:00:00Z",
    refs: ["form-1"],
    revision: 1,
    validation_state: "verified",
    validation_report: REPORT,
    ...overrides,
  };
}

function planArtifact(overrides: Partial<Artifact> = {}): Artifact {
  return {
    id: "plan-1",
    tenant_id: "t1",
    session_id: "s1",
    artifact_type: "experiment_plan",
    title: "实验方案：高镍三元电解液",
    summary: "包含 2 个步骤",
    payload: {
      template_name: "电解液评估模板",
      template_version: 2,
      objective: "验证低阻配方循环稳定性",
      sections: [{ title: "背景", content: "高镍正极匹配需求" }],
      steps: [
        { order: 1, title: "配制电解液", description: "按配比称量并溶解", duration_min: 30 },
        { order: 2, title: "循环测试", description: "0.5C 充放电 50 圈", duration_min: 120 },
      ],
      bill_of_materials: [
        { name: "LiPF6", role: "锂盐", ratio: 0.12, amount: 12, unit: "g", note: "干燥保存" },
      ],
      evidence_refs: ["literature-1"],
    },
    status: "pending_review",
    created_at: "2026-01-01T00:00:00Z",
    refs: ["plan-1", "literature-1"],
    revision: 1,
    validation_state: "unverified",
    ...overrides,
  };
}

function controlledDescriptor(
  program: string,
  sourceToolCallIds: string[],
): InterfaceDescriptor {
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program,
    surface: "message",
    source_tool_call_ids: sourceToolCallIds,
  };
}

const MOLECULE_PROGRAM =
  'root = Col([title, table])\n' +
  'title = Title("受控候选分子")\n' +
  'table = Table(["分子编号", "SMILES"], [["M-001", "O=S1(=O)CCCO1"], ["M-002", "C1COC(=O)O1"]])';

const FORMULATION_PROGRAM =
  'root = Col([title, table])\n' +
  'title = Title("受控配方配比")\n' +
  'table = Table(["组分", "配比"], [["LiPF6", 0.12], ["EC", 0.88]])';

const PLAN_PROGRAM =
  'root = Col([title, table])\n' +
  'title = Title("受控实验步骤")\n' +
  'table = Table(["步骤", "耗时（分钟）"], [["配制电解液", 30], ["循环测试", 120]])';

function freeViewProgram(artifactId: string): string {
  const html =
    "<div id='out'></div><script>var d=window.__SEXTANS_DATA__;" +
    "var r=d.records[0].data;document.getElementById('out').textContent=r.title;</script>";
  return (
    `root = Col([view])\n` +
    `view = HtmlView(${JSON.stringify(html)}, ${JSON.stringify(`artifact:${artifactId}`)}, 240, "旧产物视图")`
  );
}

function interfaceEventData(
  descriptor: InterfaceDescriptor,
  overrides: Record<string, unknown> = {},
) {
  return {
    tenant_id: "t1",
    interface_id: "call-iface",
    tool_call_id: "call-iface",
    descriptor,
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    rule: "presentation_rules",
    code: null,
    ...overrides,
  };
}

async function openWorkspace(overrides: Partial<ApiClient> = {}) {
  const openEventStream = vi.fn<ApiClient["openEventStream"]>().mockImplementation(() =>
    ({ close: vi.fn(), readyState: 0 } as unknown as EventSource),
  );
  const api = {
    listSessions: vi.fn().mockResolvedValue([task]),
    getSession: vi.fn().mockResolvedValue(task),
    openEventStream,
    listMessages: vi.fn().mockResolvedValue([]),
    listPendingConfirmations: vi.fn().mockResolvedValue([]),
    listArtifacts: vi.fn().mockResolvedValue([]),
    ...overrides,
  } as unknown as ApiClient;
  const view = render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
  await waitFor(() => expect(openEventStream).toHaveBeenCalled());
  const emit = (type: SSEEvent["type"], data: SSEEvent["data"], cursor: string) =>
    openEventStream.mock.calls[0][1]({
      type,
      data,
      cursor,
      id: `event-${cursor}`,
      session_id: task.id,
      created_at: task.created_at,
      schema_version: "1",
    });
  return { ...view, emit, openEventStream, api };
}

function emitProducingTool(
  emit: (type: SSEEvent["type"], data: SSEEvent["data"], cursor: string) => void,
  cursorBase: number,
  toolCallId: string,
  toolName: string,
  mcpServer: string,
  artifact: Artifact,
) {
  const base = {
    tenant_id: "t1",
    tool_call_id: toolCallId,
    tool_name: toolName,
    mcp_server: mcpServer,
    input: {},
  };
  emit("review.decided", {
    ...base,
    decision: "allow",
    reason: "常规查询，符合当前任务范围",
    rule: "classifier",
    review_mode: "auto",
  }, `${cursorBase}-0`);
  emit("tool_call.started", { ...base, review_result: "allow" }, `${cursorBase}-1`);
  emit("tool_call.completed", {
    ...base,
    status: "success",
    output: {
      ok: true,
      artifact_card: {
        artifact_id: artifact.id,
        artifact_type: artifact.artifact_type,
        title: artifact.title,
        summary: artifact.summary,
        payload: artifact.payload,
      },
    },
    error: null,
    duration_ms: 15,
    review_result: "allow",
  }, `${cursorBase}-2`);
  emit("artifact.created", {
    schema_version: "1",
    tenant_id: "t1",
    artifact_id: artifact.id,
    artifact_type: artifact.artifact_type,
    title: artifact.title,
    summary: artifact.summary,
    payload: artifact.payload,
    refs: artifact.refs,
    revision: artifact.revision,
    supersedes_artifact_id: null,
    tool_call_id: toolCallId,
    validation_state: artifact.validation_state,
    validation: artifact.validation_report ?? null,
  }, `${cursorBase}-3`);
}

function archiveRecord(
  id: string,
  sequence: number,
  payload: Record<string, unknown>,
): RawArchiveRecord {
  return {
    id,
    tenant_id: "t1",
    session_id: task.id,
    user_id: user.id,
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
  };
}

const ARCHIVE_STATUS: RawArchiveStatus = {
  record_count: 2,
  archive: "complete",
  prompt_trimmed: false,
  raw_missing: false,
  last_sequence: 2,
  anomaly_count: 0,
};

beforeEach(() => {
  window.localStorage.clear();
  rendererControl.throwOnRender = false;
});

describe("Workspace controlled artifact display (#176)", () => {
  it("renders candidate molecule via controlled components bound by source annotation without dataRef injection", async () => {
    const artifact = moleculeArtifact();
    const { emit, container } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    const card = (await screen.findByRole("heading", { name: "候选分子（2 个）" }))
      .closest(".artifact-card") as HTMLElement;

    await act(async () => {
      emitProducingTool(emit, 10, "call-mol-source", "publish_ranked_candidates", "properties", artifact);
      emit("interface.generated", interfaceEventData(
        controlledDescriptor(MOLECULE_PROGRAM, ["call-mol-source"]),
        { interface_id: "iface-mol", tool_call_id: "iface-mol", source_tool_call_ids: ["call-mol-source"] },
      ), "10-4");
    });

    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    expect(await within(card).findByText("受控候选分子")).toBeVisible();
    expect(within(card).getByText("O=S1(=O)CCCO1")).toBeVisible();
    expect(card.querySelector(".molecule-table")).toBeNull();
    expect(card.querySelector("iframe")).toBeNull();
    expect(card.innerHTML).not.toContain("window.__SEXTANS_DATA__=");
    expect(document.querySelectorAll('[data-generated-interface="openui"]')).toHaveLength(1);
    expect(container.textContent ?? "").not.toContain("产物视图");

    // Native status, deterministic validation and controls remain untouched.
    expect(within(card).getByText("待确认")).toBeInTheDocument();
    expect(within(card).getByText(/领域核验/)).toBeInTheDocument();
    expect(within(card).getByText("核验通过")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "编辑产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "拒绝产物" })).toBeInTheDocument();
  });

  it("renders candidate formulation via controlled components and keeps native controls and validation", async () => {
    const artifact = formulationArtifact();
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    const card = (await screen.findByRole("heading", { name: "候选配方（1 个）" }))
      .closest(".artifact-card") as HTMLElement;

    await act(async () => {
      emitProducingTool(emit, 11, "call-form-source", "validate_and_publish_formulation", "formulation", artifact);
      emit("interface.generated", interfaceEventData(
        controlledDescriptor(FORMULATION_PROGRAM, ["call-form-source"]),
        { interface_id: "iface-form", tool_call_id: "iface-form", source_tool_call_ids: ["call-form-source"] },
      ), "11-4");
    });

    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    expect(await within(card).findByText("受控配方配比")).toBeVisible();
    expect(within(card).getByText("LiPF6")).toBeVisible();
    expect(card.querySelector(".formulation-candidate")).toBeNull();
    expect(card.querySelector("iframe")).toBeNull();
    expect(within(card).getByText("待确认")).toBeInTheDocument();
    expect(within(card).getByText("核验通过")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "编辑产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "拒绝产物" })).toBeInTheDocument();
  });

  it("renders experiment plan via controlled components and keeps native export controls", async () => {
    const artifact = planArtifact();
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    const card = (await screen.findByRole("heading", { name: "实验方案：高镍三元电解液" }))
      .closest(".artifact-card") as HTMLElement;

    await act(async () => {
      emitProducingTool(emit, 12, "call-plan-source", "render_experiment_plan", "templates", artifact);
      emit("interface.generated", interfaceEventData(
        controlledDescriptor(PLAN_PROGRAM, ["call-plan-source"]),
        { interface_id: "iface-plan", tool_call_id: "iface-plan", source_tool_call_ids: ["call-plan-source"] },
      ), "12-4");
    });

    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    expect(await within(card).findByText("受控实验步骤")).toBeVisible();
    expect(card.querySelector(".plan-steps")).toBeNull();
    expect(card.querySelector("iframe")).toBeNull();
    expect(within(card).getByText("待确认")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "导出 Word" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "导出 PDF" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "编辑产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "拒绝产物" })).toBeInTheDocument();
  });

  it("falls back to heuristic card only when review downgrades/denies or validation fails", async () => {
    const artifact = moleculeArtifact();
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    const card = (await screen.findByRole("heading", { name: "候选分子（2 个）" }))
      .closest(".artifact-card") as HTMLElement;
    await act(async () => {
      emitProducingTool(emit, 13, "call-mol-source", "publish_ranked_candidates", "properties", artifact);
    });

    // Downgrade from presentation review: native heuristic card is the error fallback.
    await act(async () => {
      emit("interface.generated", interfaceEventData(
        controlledDescriptor(MOLECULE_PROGRAM, ["call-mol-source"]),
        {
          interface_id: "iface-downgrade",
          tool_call_id: "iface-downgrade",
          decision: "downgrade",
          reason: "本轮产物展示不适合完整渲染",
        },
      ), "13-5");
    });
    expect(card.querySelector(".molecule-table")).not.toBeNull();
    expect(card.querySelector('[data-generated-interface="openui"]')).toBeNull();

    // Denied review without generated interface: native card stays untouched.
    await act(async () => {
      emit("interface.generated", interfaceEventData(
        controlledDescriptor(MOLECULE_PROGRAM, ["call-mol-source"]),
        {
          interface_id: "iface-deny",
          tool_call_id: "iface-deny",
          decision: "deny",
          reason: "数值与来源不一致",
        },
      ), "13-6");
    });
    expect(card.querySelector(".molecule-table")).not.toBeNull();
    expect(card.querySelector('[data-generated-interface="openui"]')).toBeNull();

    // Program fails strict frontend validation (unknown component): native fallback.
    const invalidProgram = `${MOLECULE_PROGRAM}\nbroken = UnknownWidget("无效")`;
    await act(async () => {
      emit("interface.generated", interfaceEventData(
        controlledDescriptor(invalidProgram, ["call-mol-source"]),
        { interface_id: "iface-invalid", tool_call_id: "iface-invalid" },
      ), "13-7");
    });
    expect(card.querySelector(".molecule-table")).not.toBeNull();
    expect(within(card).getByText("1,3-丙烷磺酸内酯")).toBeInTheDocument();
    expect(card.querySelector('[data-generated-interface="openui"]')).toBeNull();
    expect(card.querySelector('[role="alert"]')).toBeNull();

    // Native status and controls survive all fallback paths.
    expect(within(card).getByText("待确认")).toBeInTheDocument();
    expect(within(card).getByText("核验通过")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "编辑产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "拒绝产物" })).toBeInTheDocument();
  });

  it("falls back to heuristic card when the controlled renderer throws at runtime", async () => {
    const artifact = moleculeArtifact();
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    const card = (await screen.findByRole("heading", { name: "候选分子（2 个）" }))
      .closest(".artifact-card") as HTMLElement;
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      rendererControl.throwOnRender = true;
      await act(async () => {
        emitProducingTool(emit, 14, "call-mol-source", "publish_ranked_candidates", "properties", artifact);
        emit("interface.generated", interfaceEventData(
          controlledDescriptor(MOLECULE_PROGRAM, ["call-mol-source"]),
          { interface_id: "iface-crash", tool_call_id: "iface-crash" },
        ), "14-4");
      });

      await waitFor(() => expect(card.querySelector(".molecule-table")).not.toBeNull());
      expect(within(card).getByText("1,3-丙烷磺酸内酯")).toBeInTheDocument();
      expect(card.querySelector('[data-generated-interface="openui"]')).toBeNull();
      expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
      expect(within(card).getByText("核验通过")).toBeInTheDocument();
    } finally {
      rendererControl.throwOnRender = false;
      errorSpy.mockRestore();
    }
  });

  it("binds each controlled interface to its own artifact by source tool call id without mixing", async () => {
    const molecule = moleculeArtifact({ id: "art-a", title: "候选分子 A" });
    const formulation = formulationArtifact({ id: "form-a", title: "候选配方 A" });
    const { emit, container } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([molecule, formulation]),
    });
    await screen.findByRole("heading", { name: "候选分子 A" });
    await screen.findByRole("heading", { name: "候选配方 A" });

    await act(async () => {
      emitProducingTool(emit, 15, "call-tool-a", "publish_ranked_candidates", "properties", molecule);
      emitProducingTool(emit, 16, "call-tool-b", "validate_and_publish_formulation", "formulation", formulation);
      emit("interface.generated", interfaceEventData(
        controlledDescriptor(MOLECULE_PROGRAM, ["call-tool-a"]),
        { interface_id: "iface-a", tool_call_id: "iface-a", source_tool_call_ids: ["call-tool-a"] },
      ), "16-4");
      emit("interface.generated", interfaceEventData(
        controlledDescriptor(FORMULATION_PROGRAM, ["call-tool-b"]),
        { interface_id: "iface-b", tool_call_id: "iface-b", source_tool_call_ids: ["call-tool-b"] },
      ), "16-5");
    });

    const moleculeCard = screen.getByRole("heading", { name: "候选分子 A" })
      .closest(".artifact-card") as HTMLElement;
    const formulationCard = screen.getByRole("heading", { name: "候选配方 A" })
      .closest(".artifact-card") as HTMLElement;
    await waitFor(() =>
      expect(moleculeCard.querySelector('[data-interface-id="iface-a"]')).not.toBeNull(),
    );
    await waitFor(() =>
      expect(formulationCard.querySelector('[data-interface-id="iface-b"]')).not.toBeNull(),
    );
    expect(moleculeCard.querySelector('[data-interface-id="iface-b"]')).toBeNull();
    expect(formulationCard.querySelector('[data-interface-id="iface-a"]')).toBeNull();
    expect(container.querySelectorAll('[data-generated-interface="openui"]')).toHaveLength(2);

    // A multi-artifact source interface stays standalone in message stream and hijacks neither card.
    await act(async () => {
      emit("interface.generated", interfaceEventData(
        controlledDescriptor(MOLECULE_PROGRAM, ["call-tool-a", "call-tool-b"]),
        { interface_id: "iface-both", tool_call_id: "iface-both", source_tool_call_ids: ["call-tool-a", "call-tool-b"] },
      ), "16-6");
    });
    await waitFor(() =>
      expect(container.querySelector('[data-interface-id="iface-both"]')).not.toBeNull(),
    );
    const standalone = container.querySelector('[data-interface-id="iface-both"]') as HTMLElement;
    expect(standalone.closest(".artifact-card")).toBeNull();
    expect(moleculeCard.querySelector('[data-interface-id="iface-both"]')).toBeNull();
    expect(formulationCard.querySelector('[data-interface-id="iface-both"]')).toBeNull();
  });

  it("keeps native edit and confirm flow and returns to controlled view after saving", async () => {
    const artifact = moleculeArtifact();
    const decideArtifact = vi
      .fn()
      .mockImplementation(
        (_sessionId: string, _artifactId: string, action: string, payload?: Record<string, unknown>) =>
          Promise.resolve({
            ...artifact,
            status: action === "confirm" ? "approved" : artifact.status,
            payload: action === "edit" && payload ? payload : artifact.payload,
          }),
      );
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
      decideArtifact,
    });
    const card = (await screen.findByRole("heading", { name: "候选分子（2 个）" }))
      .closest(".artifact-card") as HTMLElement;
    await act(async () => {
      emitProducingTool(emit, 17, "call-mol-source", "publish_ranked_candidates", "properties", artifact);
      emit("interface.generated", interfaceEventData(
        controlledDescriptor(MOLECULE_PROGRAM, ["call-mol-source"]),
      ), "17-4");
    });
    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );

    fireEvent.click(within(card).getByRole("button", { name: "编辑产物" }));
    expect(card.querySelector('[data-generated-interface="openui"]')).toBeNull();
    const nameInputs = within(card).getAllByLabelText("名称");
    expect(nameInputs).toHaveLength(2);
    fireEvent.change(nameInputs[0], { target: { value: "1,3-丙烷磺酸内酯（修订）" } });
    await act(async () => {
      fireEvent.click(within(card).getByRole("button", { name: "保存修改" }));
    });
    expect(decideArtifact).toHaveBeenCalledOnce();
    expect(decideArtifact.mock.calls[0][2]).toBe("edit");
    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );

    await act(async () => {
      fireEvent.click(within(card).getByRole("button", { name: "确认产物" }));
    });
    expect(decideArtifact).toHaveBeenLastCalledWith("s1", "art-1", "confirm", undefined);
    await waitFor(() => expect(within(card).getByText("已确认")).toBeInTheDocument());
  });

  it("restores controlled artifact interfaces from raw archive tool_call_id and artifact_identity after refresh", async () => {
    const artifact = moleculeArtifact();
    const descriptor = controlledDescriptor(MOLECULE_PROGRAM, ["call-mcp-archive"]);
    const records: RawArchiveRecord[] = [
      archiveRecord("raw-mcp", 1, {
        tool_call_id: "call-mcp-archive",
        tool_name: "publish_ranked_candidates",
        status: "success",
        artifact_identity: artifact.id,
        output: {
          ok: true,
          artifact_card: {
            artifact_id: artifact.id,
            artifact_type: artifact.artifact_type,
            payload: artifact.payload,
          },
        },
      }),
      archiveRecord("raw-iface", 2, {
        tool_call_id: "call-iface-archive",
        tool_name: "generate_interface",
        status: "success",
        output: {
          ok: true,
          interface_id: "call-iface-archive",
          schema_version: "1",
          descriptor,
          presentation: {
            decision: "allow",
            reason: "界面描述符合受控组件与确定性要求",
            rule: "presentation_rules",
            code: null,
          },
        },
      }),
    ];
    const { container } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
      getRawArchive: vi.fn().mockResolvedValue({ status: ARCHIVE_STATUS, records }),
    });

    const card = (await screen.findByRole("heading", { name: "候选分子（2 个）" }))
      .closest(".artifact-card") as HTMLElement;
    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    expect(await within(card).findByText("受控候选分子")).toBeVisible();
    expect(card.querySelector("iframe")).toBeNull();
    expect(container.querySelectorAll('[data-generated-interface="openui"]')).toHaveLength(1);
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
    expect(within(card).getByText("核验通过")).toBeInTheDocument();
  });

  it("keeps legacy archived dataRef artifact interfaces read-only replayable via legacy path", async () => {
    const artifact = moleculeArtifact();
    const legacyDescriptor: InterfaceDescriptor = {
      schema_version: "sextans.interface.v1",
      kind: "openui_lang",
      library: "@openuidev/intelligent-ui-library",
      library_version: "0.0.7",
      program: freeViewProgram(artifact.id),
    };
    const records = [
      archiveRecord("raw-iface", 1, {
        tool_call_id: "call-iface-archive",
        tool_name: "generate_interface",
        status: "success",
        output: {
          ok: true,
          interface_id: "call-iface-archive",
          schema_version: "1",
          descriptor: legacyDescriptor,
          presentation: {
            decision: "allow",
            reason: "历史归档界面回放",
            rule: "presentation_rules",
            code: null,
          },
        },
      }),
    ];
    const { container } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
      getRawArchive: vi.fn().mockResolvedValue({ status: ARCHIVE_STATUS, records }),
    });

    const card = (await screen.findByRole("heading", { name: "候选分子（2 个）" }))
      .closest(".artifact-card") as HTMLElement;
    await waitFor(() =>
      expect(card.querySelector('[data-free-view="frame"]')).not.toBeNull(),
    );
    expect(card.querySelector(".molecule-table")).toBeNull();
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
    expect(container.querySelectorAll("iframe")).toHaveLength(1);
  });

  it("never injects live dataRef free views into artifact cards or native tables", async () => {
    const artifact = moleculeArtifact();
    const legacyDescriptor: InterfaceDescriptor = {
      schema_version: "sextans.interface.v1",
      kind: "openui_lang",
      library: "@openuidev/intelligent-ui-library",
      library_version: "0.0.7",
      program: freeViewProgram(artifact.id),
    };
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    const card = (await screen.findByRole("heading", { name: "候选分子（2 个）" }))
      .closest(".artifact-card") as HTMLElement;
    await act(async () => {
      emit("interface.generated", interfaceEventData(legacyDescriptor, {
        interface_id: "iface-live-legacy",
        tool_call_id: "iface-live-legacy",
      }), "20-0");
    });

    await screen.findByText("此界面暂不可用，已降级为文字说明。");
    expect(card.querySelector('[data-free-view="frame"]')).toBeNull();
    expect(card.querySelector(".molecule-table")).not.toBeNull();
    expect(document.querySelector("iframe")).toBeNull();
    expect((window as unknown as Record<string, unknown>).__SEXTANS_DATA__).toBeUndefined();
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
  });
});
