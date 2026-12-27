import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ApiClient,
  Artifact,
  RawArchiveRecord,
  RawArchiveStatus,
  Session,
  SSEEvent,
  User,
} from "@sextans/api-client";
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
    validation_report: {
      status: "passed",
      scope: { covered: ["ratio.sum"], limitations: ["仅通过当前编码规则"] },
      violations: [],
      warnings: [],
      indeterminate: [],
    },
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
    validation_report: {
      status: "passed",
      scope: { covered: ["ratio.sum"], limitations: ["仅通过当前编码规则"] },
      violations: [],
      warnings: [],
      indeterminate: [],
    },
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

function freeViewDescriptor(refs: string | string[], html: string) {
  const dataRef = JSON.stringify(refs);
  const program = `root = Col([view])\nview = HtmlView(${JSON.stringify(html)}, ${dataRef}, 240, "产物视图")`;
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program,
  };
}

const ARTIFACT_HTML =
  '<div id="out"></div><script>var d=window.__SEXTANS_DATA__;var r=d&&d.records&&d.records[0]?d.records[0].data:null;document.getElementById("out").textContent=r?r.title:"无数据";</script>';

function interfaceEventData(refs: string | string[], overrides: Record<string, unknown> = {}) {
  return {
    tenant_id: "t1",
    interface_id: "call-iface",
    tool_call_id: "call-iface",
    descriptor: freeViewDescriptor(refs, ARTIFACT_HTML),
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    rule: "presentation_rules",
    code: null,
    ...overrides,
  };
}

function injectedData(container: HTMLElement) {
  const frame = container.querySelector('[data-free-view="frame"]') as HTMLIFrameElement | null;
  expect(frame).not.toBeNull();
  const srcDoc = frame?.getAttribute("srcdoc") ?? "";
  const marker = "window.__SEXTANS_DATA__=";
  const start = srcDoc.indexOf(marker);
  expect(start).toBeGreaterThan(-1);
  const end = srcDoc.indexOf(";</script>", start);
  return JSON.parse(srcDoc.slice(start + marker.length, end)) as {
    refs: string[];
    records: Array<{ ref: string; kind: string; id: string; data: Record<string, unknown> }>;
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

beforeEach(() => window.localStorage.clear());

describe("Workspace artifact display migration", () => {
  it("renders a candidate molecule artifact through its free view with injected authoritative data and keeps native controls", async () => {
    const artifact = moleculeArtifact();
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "候选分子（2 个）" })).toBeInTheDocument(),
    );
    await act(async () => {
      emit("interface.generated", interfaceEventData("artifact:art-1"), "20-0");
    });

    const heading = screen.getByRole("heading", { name: "候选分子（2 个）" });
    const card = heading.closest(".artifact-card") as HTMLElement;
    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );

    const injected = injectedData(card);
    expect(injected.refs).toEqual(["artifact:art-1"]);
    expect(injected.records).toHaveLength(1);
    expect(injected.records[0].kind).toBe("artifact");
    expect(injected.records[0].id).toBe("art-1");
    expect(injected.records[0].data).toMatchObject({
      id: "art-1",
      artifact_type: "molecule_candidates",
      title: "候选分子（2 个）",
      summary: "已按 HOMO 能级排序",
      validation_state: "verified",
    });
    expect(
      (injected.records[0].data.payload as { candidates: Array<{ name: string }> }).candidates[0]
        .name,
    ).toBe("1,3-丙烷磺酸内酯");

    // Native shell, status, validation report and controls stay untouched.
    expect(within(card).getByText("待确认")).toBeInTheDocument();
    expect(within(card).getByText(/领域核验/)).toBeInTheDocument();
    expect(within(card).getByText("核验通过")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "编辑产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "拒绝产物" })).toBeInTheDocument();
    // The fixed body is replaced rather than duplicated, and the interface is not rendered twice.
    expect(card.querySelector(".molecule-table")).toBeNull();
    expect(document.querySelectorAll('[data-generated-interface="openui"]')).toHaveLength(1);
  });

  it("renders a candidate formulation artifact through its free view with native controls and validation state", async () => {
    const artifact = formulationArtifact();
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "候选配方（1 个）" })).toBeInTheDocument(),
    );
    await act(async () => {
      emit(
        "interface.generated",
        interfaceEventData("artifact:form-1", { interface_id: "call-form", tool_call_id: "call-form" }),
        "21-0",
      );
    });

    const card = screen
      .getByRole("heading", { name: "候选配方（1 个）" })
      .closest(".artifact-card") as HTMLElement;
    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    const injected = injectedData(card);
    expect(injected.refs).toEqual(["artifact:form-1"]);
    expect(injected.records[0].data).toMatchObject({
      id: "form-1",
      artifact_type: "formulation_candidates",
      validation_state: "verified",
    });
    expect(
      (injected.records[0].data.payload as { candidates: Array<{ name: string }> }).candidates[0]
        .name,
    ).toBe("低阻配方 A");
    expect(card.querySelector(".formulation-candidate")).toBeNull();
    expect(within(card).getByText("待确认")).toBeInTheDocument();
    expect(within(card).getByText("核验通过")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "编辑产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "拒绝产物" })).toBeInTheDocument();
    expect(document.querySelectorAll('[data-generated-interface="openui"]')).toHaveLength(1);
  });

  it("renders an experiment plan artifact through its free view and keeps native export and review controls", async () => {
    const artifact = planArtifact();
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "实验方案：高镍三元电解液" })).toBeInTheDocument(),
    );
    await act(async () => {
      emit(
        "interface.generated",
        interfaceEventData("artifact:plan-1", { interface_id: "call-plan", tool_call_id: "call-plan" }),
        "22-0",
      );
    });

    const card = screen
      .getByRole("heading", { name: "实验方案：高镍三元电解液" })
      .closest(".artifact-card") as HTMLElement;
    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    const injected = injectedData(card);
    expect(injected.refs).toEqual(["artifact:plan-1"]);
    expect(injected.records[0].data).toMatchObject({
      id: "plan-1",
      artifact_type: "experiment_plan",
      validation_state: "unverified",
    });
    expect(
      (injected.records[0].data.payload as { steps: Array<{ title: string }> }).steps[0].title,
    ).toBe("配制电解液");
    expect(card.querySelector(".plan-steps")).toBeNull();
    expect(within(card).getByText("待确认")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "导出 Word" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "导出 PDF" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "编辑产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "拒绝产物" })).toBeInTheDocument();
    expect(document.querySelectorAll('[data-generated-interface="openui"]')).toHaveLength(1);
  });

  it("falls back to the fixed candidate table when the bound interface is downgraded", async () => {
    const artifact = moleculeArtifact();
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "候选分子（2 个）" })).toBeInTheDocument(),
    );
    await act(async () => {
      emit(
        "interface.generated",
        interfaceEventData("artifact:art-1", {
          interface_id: "call-downgrade",
          tool_call_id: "call-downgrade",
          decision: "downgrade",
          reason: "本轮数据不适合完整渲染，已降级为文字说明",
          rule: "presentation_classifier",
        }),
        "23-0",
      );
    });

    const card = screen
      .getByRole("heading", { name: "候选分子（2 个）" })
      .closest(".artifact-card") as HTMLElement;
    await waitFor(() => expect(card.querySelector(".molecule-table")).not.toBeNull());
    expect(within(card).getByText("1,3-丙烷磺酸内酯")).toBeInTheDocument();
    expect(within(card).getByText("M-001")).toBeInTheDocument();
    expect(card.querySelector('[data-generated-interface="openui"]')).toBeNull();
    expect(document.querySelector('[data-generated-interface]')).toBeNull();
    // Native controls and validation state are untouched by the fallback.
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "编辑产物" })).toBeInTheDocument();
    expect(within(card).getByText("核验通过")).toBeInTheDocument();
  });

  it("renders generic artifact card content (evidence list) through its bound interface", async () => {
    const artifact: Artifact = {
      id: "ev-1",
      tenant_id: "t1",
      session_id: "s1",
      artifact_type: "evidence_list",
      title: "证据列表",
      summary: "已整理 2 条文献依据",
      payload: { evidence: [{ title: "文献 A", ref: "doi:10.1/a" }] },
      status: "pending_review",
      created_at: "2026-01-01T00:00:00Z",
      refs: ["ev-1"],
      revision: 1,
    };
    const listArtifacts = vi.fn().mockResolvedValue([artifact]);
    const { emit } = await openWorkspace({ listArtifacts });
    await waitFor(() => expect(screen.getByRole("heading", { name: "证据列表" })).toBeInTheDocument());
    await act(async () => {
      emit(
        "interface.generated",
        interfaceEventData("artifact:ev-1", { interface_id: "call-evidence", tool_call_id: "call-evidence" }),
        "30-0",
      );
    });

    const card = screen
      .getByRole("heading", { name: "证据列表" })
      .closest(".artifact-card") as HTMLElement;
    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    const injected = injectedData(card);
    expect(injected.records[0].id).toBe("ev-1");
    expect(injected.records[0].data).toMatchObject({
      artifact_type: "evidence_list",
      title: "证据列表",
      summary: "已整理 2 条文献依据",
    });
    expect(within(card).getByText("待确认")).toBeInTheDocument();
    expect(within(card).getByText("证据列表", { selector: ".artifact-kicker" })).toBeInTheDocument();
  });

  it("falls back to the fixed card when the bound program fails validation", async () => {
    const artifact = moleculeArtifact();
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "候选分子（2 个）" })).toBeInTheDocument(),
    );
    const invalidDescriptor = {
      ...freeViewDescriptor("artifact:art-1", ARTIFACT_HTML),
      program:
        'root = Col([view, broken])\n' +
        `view = HtmlView(${JSON.stringify(ARTIFACT_HTML)}, "artifact:art-1")` +
        '\nbroken = UnknownWidget("损坏的展示")',
    };
    await act(async () => {
      emit(
        "interface.generated",
        interfaceEventData("artifact:art-1", {
          interface_id: "call-invalid",
          tool_call_id: "call-invalid",
          descriptor: invalidDescriptor,
        }),
        "24-0",
      );
    });

    const card = screen
      .getByRole("heading", { name: "候选分子（2 个）" })
      .closest(".artifact-card") as HTMLElement;
    await waitFor(() => expect(card.querySelector(".molecule-table")).not.toBeNull());
    expect(within(card).getByText("碳酸亚乙烯酯")).toBeInTheDocument();
    expect(document.querySelector('[data-generated-interface]')).toBeNull();
    expect(within(card).getByRole("button", { name: "拒绝产物" })).toBeInTheDocument();
    expect(within(card).getByText("待确认")).toBeInTheDocument();
  });

  it("keeps old artifacts without generated interfaces on the existing fixed cards", async () => {
    await openWorkspace({ listArtifacts: vi.fn().mockResolvedValue([moleculeArtifact()]) });

    const card = (await screen.findByRole("heading", { name: "候选分子（2 个）" }))
      .closest(".artifact-card") as HTMLElement;
    expect(card.querySelector(".molecule-table")).not.toBeNull();
    expect(within(card).getByText("1,3-丙烷磺酸内酯")).toBeInTheDocument();
    expect(document.querySelector('[data-generated-interface]')).toBeNull();
  });

  it("binds each generated interface to its own artifact without mixing records", async () => {
    const molecule = moleculeArtifact({ id: "art-a", title: "候选分子 A" });
    const formulation = formulationArtifact({ id: "form-a", title: "候选配方 A" });
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([molecule, formulation]),
    });
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "候选分子 A" })).toBeInTheDocument(),
    );
    await act(async () => {
      emit(
        "interface.generated",
        interfaceEventData("artifact:art-a", {
          interface_id: "call-a",
          tool_call_id: "call-a",
          descriptor: freeViewDescriptor("artifact:art-a", ARTIFACT_HTML),
        }),
        "25-0",
      );
      emit(
        "interface.generated",
        interfaceEventData("artifact:form-a", {
          interface_id: "call-b",
          tool_call_id: "call-b",
          descriptor: freeViewDescriptor("artifact:form-a", ARTIFACT_HTML),
        }),
        "26-0",
      );
    });

    const moleculeCard = screen
      .getByRole("heading", { name: "候选分子 A" })
      .closest(".artifact-card") as HTMLElement;
    const formulationCard = screen
      .getByRole("heading", { name: "候选配方 A" })
      .closest(".artifact-card") as HTMLElement;
    await waitFor(() =>
      expect(moleculeCard.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    await waitFor(() =>
      expect(formulationCard.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    expect(injectedData(moleculeCard).records.map((record) => record.id)).toEqual(["art-a"]);
    expect(injectedData(formulationCard).records.map((record) => record.id)).toEqual(["form-a"]);
    expect(moleculeCard.querySelector('[data-interface-id="call-b"]')).toBeNull();
    expect(formulationCard.querySelector('[data-interface-id="call-a"]')).toBeNull();
    expect(document.querySelectorAll('[data-generated-interface="openui"]')).toHaveLength(2);
  });

  it("keeps a multi-artifact free view standalone instead of hijacking either artifact card", async () => {
    const molecule = moleculeArtifact({ id: "art-a", title: "候选分子 A" });
    const formulation = formulationArtifact({ id: "form-a", title: "候选配方 A" });
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([molecule, formulation]),
    });
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "候选分子 A" })).toBeInTheDocument(),
    );
    await act(async () => {
      emit(
        "interface.generated",
        interfaceEventData(["artifact:art-a", "artifact:form-a"], {
          interface_id: "call-both",
          tool_call_id: "call-both",
          descriptor: freeViewDescriptor(["artifact:art-a", "artifact:form-a"], ARTIFACT_HTML),
        }),
        "27-0",
      );
    });

    const generated = await waitFor(() => {
      const node = document.querySelector('[data-generated-interface="openui"]');
      expect(node).not.toBeNull();
      return node as HTMLElement;
    });
    expect(generated.closest(".artifact-card")).toBeNull();
    const moleculeCard = screen
      .getByRole("heading", { name: "候选分子 A" })
      .closest(".artifact-card") as HTMLElement;
    const formulationCard = screen
      .getByRole("heading", { name: "候选配方 A" })
      .closest(".artifact-card") as HTMLElement;
    expect(moleculeCard.querySelector(".molecule-table")).not.toBeNull();
    expect(formulationCard.querySelector(".formulation-candidate")).not.toBeNull();
    expect(moleculeCard.querySelector('[data-generated-interface]')).toBeNull();
    expect(formulationCard.querySelector('[data-generated-interface]')).toBeNull();
  });

  it("lets the latest bound interface for an artifact replace the earlier one", async () => {
    const artifact = moleculeArtifact();
    const { emit } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "候选分子（2 个）" })).toBeInTheDocument(),
    );
    await act(async () => {
      emit(
        "interface.generated",
        interfaceEventData("artifact:art-1", { interface_id: "call-1", tool_call_id: "call-1" }),
        "28-0",
      );
      emit(
        "interface.generated",
        interfaceEventData("artifact:art-1", { interface_id: "call-2", tool_call_id: "call-2" }),
        "28-1",
      );
    });

    const card = screen
      .getByRole("heading", { name: "候选分子（2 个）" })
      .closest(".artifact-card") as HTMLElement;
    await waitFor(() =>
      expect(card.querySelector('[data-interface-id="call-2"]')).not.toBeNull(),
    );
    expect(card.querySelector('[data-interface-id="call-1"]')).toBeNull();
    expect(document.querySelectorAll('[data-generated-interface="openui"]')).toHaveLength(1);
  });

  it("keeps native edit controls and returns to the generated view after saving", async () => {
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
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "候选分子（2 个）" })).toBeInTheDocument(),
    );
    await act(async () => {
      emit(
        "interface.generated",
        interfaceEventData("artifact:art-1", { interface_id: "call-edit", tool_call_id: "call-edit" }),
        "29-0",
      );
    });
    const card = screen
      .getByRole("heading", { name: "候选分子（2 个）" })
      .closest(".artifact-card") as HTMLElement;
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
    expect(decideArtifact.mock.calls[0][0]).toBe("s1");
    expect(decideArtifact.mock.calls[0][1]).toBe("art-1");
    expect(decideArtifact.mock.calls[0][2]).toBe("edit");
    const savedPayload = decideArtifact.mock.calls[0][3] as {
      candidates: Array<{ name: string }>;
    };
    expect(savedPayload.candidates[0].name).toBe("1,3-丙烷磺酸内酯（修订）");
    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    await waitFor(() =>
      expect(
        (injectedData(card).records[0].data.payload as { candidates: Array<{ name: string }> })
          .candidates[0].name,
      ).toBe("1,3-丙烷磺酸内酯（修订）"),
    );

    await act(async () => {
      fireEvent.click(within(card).getByRole("button", { name: "确认产物" }));
    });
    expect(decideArtifact).toHaveBeenLastCalledWith("s1", "art-1", "confirm", undefined);
    await waitFor(() => expect(within(card).getByText("已确认")).toBeInTheDocument());
    // The generated content and its native controls coexist after confirmation.
    expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
  });

  it("restores artifact-bound generated views from the raw archive after a refresh", async () => {
    const artifact = moleculeArtifact();
    const archiveStatus: RawArchiveStatus = {
      record_count: 1, archive: "complete", prompt_trimmed: false, raw_missing: false,
      last_sequence: 1, anomaly_count: 0,
    };
    const descriptor = freeViewDescriptor("artifact:art-1", ARTIFACT_HTML);
    const archiveRecord: RawArchiveRecord = {
      id: "raw-iface",
      tenant_id: "t1",
      session_id: "s1",
      user_id: "u1",
      run_id: "run-1",
      sequence: 1,
      actor_kind: "main_assistant",
      actor_id: "main",
      role: "assistant",
      kind: "tool.result",
      payload: {
        tool_call_id: "call-archive",
        tool_name: "generate_interface",
        status: "success",
        output: {
          ok: true,
          interface_id: "call-archive",
          schema_version: "1",
          descriptor,
          presentation: {
            decision: "allow",
            reason: "界面描述符合受控组件与确定性要求",
            rule: "presentation_rules",
            code: null,
          },
        },
      },
      payload_text: "{}",
      sha256: "a".repeat(64),
      source: "raw_runtime",
      integrity: "complete",
      integrity_verified: true,
      history_completeness: "complete",
      correlation_id: "call-archive",
      causation_id: null,
      references: [],
      created_at: "2026-01-01T00:00:00Z",
    };
    await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
      getRawArchive: vi.fn().mockResolvedValue({ status: archiveStatus, records: [archiveRecord] }),
    });

    const card = (await screen.findByRole("heading", { name: "候选分子（2 个）" }))
      .closest(".artifact-card") as HTMLElement;
    await waitFor(() =>
      expect(card.querySelector('[data-generated-interface="openui"]')).not.toBeNull(),
    );
    expect(injectedData(card).records[0].id).toBe("art-1");
    expect(within(card).getByRole("button", { name: "确认产物" })).toBeInTheDocument();
  });

  it("falls back to the fixed card when the archived bound interface is downgraded", async () => {
    const artifact = moleculeArtifact();
    const archiveStatus: RawArchiveStatus = {
      record_count: 1, archive: "complete", prompt_trimmed: false, raw_missing: false,
      last_sequence: 1, anomaly_count: 0,
    };
    const descriptor = freeViewDescriptor("artifact:art-1", ARTIFACT_HTML);
    const archiveRecord: RawArchiveRecord = {
      id: "raw-downgraded",
      tenant_id: "t1",
      session_id: "s1",
      user_id: "u1",
      run_id: "run-1",
      sequence: 1,
      actor_kind: "main_assistant",
      actor_id: "main",
      role: "assistant",
      kind: "tool.result",
      payload: {
        tool_call_id: "call-downgraded",
        tool_name: "generate_interface",
        status: "success",
        output: {
          ok: true,
          interface_id: "call-downgraded",
          schema_version: "1",
          descriptor,
          presentation: {
            decision: "downgrade",
            reason: "本轮数据不适合完整渲染，已降级为文字说明",
            rule: "presentation_classifier",
            code: null,
          },
        },
      },
      payload_text: "{}",
      sha256: "a".repeat(64),
      source: "raw_runtime",
      integrity: "complete",
      integrity_verified: true,
      history_completeness: "complete",
      correlation_id: "call-downgraded",
      causation_id: null,
      references: [],
      created_at: "2026-01-01T00:00:00Z",
    };
    await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
      getRawArchive: vi.fn().mockResolvedValue({ status: archiveStatus, records: [archiveRecord] }),
    });

    const card = (await screen.findByRole("heading", { name: "候选分子（2 个）" }))
      .closest(".artifact-card") as HTMLElement;
    await waitFor(() => expect(card.querySelector(".molecule-table")).not.toBeNull());
    expect(within(card).getByText("1,3-丙烷磺酸内酯")).toBeInTheDocument();
    expect(document.querySelector('[data-generated-interface]')).toBeNull();
  });
});
