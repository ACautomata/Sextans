import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ApiClient,
  InterfaceDescriptor,
  RawArchiveRecord,
  RawArchiveStatus,
  Session,
  SSEEvent,
  User,
} from "@sextans/api-client";
import { Workspace } from "./components/Workspace";
import { loadConformerSamples } from "./test/conformer-fixture";

const user: User = {
  id: "u1",
  tenant_id: "t1",
  username: "lin",
  display_name: "林工",
  role: "member",
};

const task: Session = {
  id: "s1",
  tenant_id: "t1",
  user_id: user.id,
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

const ARCHIVE_STATUS: RawArchiveStatus = {
  record_count: 2,
  archive: "complete",
  prompt_trimmed: false,
  raw_missing: false,
  last_sequence: 2,
  anomaly_count: 0,
};

function moleculeProgram(atoms: unknown, bonds: unknown, message?: string): string {
  const messageArg = message !== undefined ? `, ${JSON.stringify(message)}` : "";
  return `root = Col([view])\nview = Molecule3D(${JSON.stringify(atoms)}, ${JSON.stringify(bonds)}, "乙醇三维构象", 360${messageArg})`;
}

function descriptorFor(program: string, sourceIds: string[] = ["call-props-3d"]): InterfaceDescriptor {
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program,
    source_tool_call_ids: sourceIds,
  };
}

function interfaceEvent(program: string, overrides: Record<string, unknown> = {}) {
  return {
    tenant_id: "t1",
    interface_id: "call-iface-3d",
    tool_call_id: "call-iface-3d",
    descriptor: descriptorFor(program),
    decision: "allow",
    reason: "三维视图坐标与来源一致",
    rule: "presentation_rules",
    code: null,
    ...overrides,
  };
}

function archiveRecord(overrides: Partial<RawArchiveRecord>): RawArchiveRecord {
  return {
    id: "r1",
    tenant_id: "t1",
    session_id: task.id,
    user_id: user.id,
    run_id: "run-1",
    sequence: 1,
    actor_kind: "main_assistant",
    actor_id: "main",
    role: "assistant",
    kind: "tool.result",
    payload: {},
    payload_text: "{}",
    sha256: "a".repeat(64),
    source: "raw_runtime",
    integrity: "complete",
    integrity_verified: true,
    history_completeness: "complete",
    correlation_id: null,
    causation_id: null,
    references: [],
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

function archivedGenerateInterface(descriptor: InterfaceDescriptor): RawArchiveRecord {
  return archiveRecord({
    id: "r-iface",
    sequence: 2,
    correlation_id: "call-iface-3d",
    payload: {
      tool_call_id: "call-iface-3d",
      tool_name: "generate_interface",
      status: "success",
      output: {
        ok: true,
        interface_id: "call-iface-3d",
        schema_version: "1",
        descriptor,
        presentation: {
          decision: "allow",
          reason: "三维视图坐标与来源一致",
          rule: "presentation_rules",
          code: null,
        },
      },
    },
  });
}

async function openWorkspace(overrides: Partial<ApiClient> = {}) {
  const openEventStream = vi
    .fn<ApiClient["openEventStream"]>()
    .mockImplementation(() => ({ close: vi.fn(), readyState: 0 } as unknown as EventSource));
  const api = {
    listSessions: vi.fn().mockResolvedValue([task]),
    getSession: vi.fn().mockResolvedValue(task),
    openEventStream,
    listMessages: vi.fn().mockResolvedValue([]),
    listPendingConfirmations: vi.fn().mockResolvedValue([]),
    listArtifacts: vi.fn().mockResolvedValue([]),
    getHotNote: vi
      .fn()
      .mockResolvedValue({ ok: true, schema_version: "1", session_id: "s1", version: 0, note: null }),
    getTeamBoard: vi.fn().mockResolvedValue({ tasks: [], messages: [] }),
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
  return { ...view, emit, openEventStream };
}

function emitConformerQuery(
  emit: (type: SSEEvent["type"], data: SSEEvent["data"], cursor: string) => void,
  output: unknown,
) {
  const base = {
    tenant_id: "t1",
    tool_call_id: "call-props-3d",
    tool_name: "compute_properties",
    mcp_server: "properties",
    input: { smiles: ["CCO"], properties: ["molecular_weight"], include_conformer: true },
  };
  emit(
    "review.decided",
    {
      ...base,
      decision: "allow",
      reason: "常规物性计算",
      rule: "classifier",
      review_mode: "auto",
    },
    "10-0",
  );
  emit("tool_call.started", { ...base, review_result: "allow" }, "10-1");
  emit(
    "tool_call.completed",
    {
      ...base,
      status: "success",
      output,
      error: null,
      duration_ms: 15,
      review_result: "allow",
    },
    "10-2",
  );
}

function atomTuples(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll("[data-molecule3d-atom]"))
    .map((node) =>
      [
        node.getAttribute("data-element"),
        node.getAttribute("data-x"),
        node.getAttribute("data-y"),
        node.getAttribute("data-z"),
      ].join("|"),
    )
    .sort();
}

function atomPositions(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll("[data-molecule3d-atom]"))
    .map((node) => {
      const circle = node.querySelector("circle");
      return `${node.getAttribute("data-molecule3d-atom")}:${circle?.getAttribute("cx")},${circle?.getAttribute("cy")}`;
    })
    .sort();
}

beforeEach(() => {
  window.localStorage.clear();
  delete (window as unknown as Record<string, unknown>).__SEXTANS_DATA__;
});

afterEach(() => {
  cleanup();
});

describe("Workspace controlled 3D molecular view", () => {
  it("renders Molecule3D in message stream with local interactions and zero host data injection", async () => {
    const ethanol = loadConformerSamples().ethanol.results[0].conformer!;
    const { emit, container } = await openWorkspace();
    await act(async () => {
      emitConformerQuery(emit, loadConformerSamples().ethanol);
      emit(
        "interface.generated",
        interfaceEvent(moleculeProgram(ethanol.atoms, ethanol.bonds)),
        "11-0",
      );
    });

    const root = await waitFor(() => {
      const node = container.querySelector('[data-molecule3d="root"]') as HTMLElement | null;
      expect(node).not.toBeNull();
      return node!;
    });
    expect(root.getAttribute("data-atom-count")).toBe(String(ethanol.atoms.length));
    expect(root.getAttribute("data-bond-count")).toBe(String(ethanol.bonds.length));
    const record = container.querySelector('[data-query-record="call-props-3d"]') as HTMLElement;
    expect(record.getAttribute("data-query-record-display")).toBe("generated");
    expect(
      atomTuples(container).includes(`${ethanol.atoms[0].element}|${ethanol.atoms[0].x}|${ethanol.atoms[0].y}|${ethanol.atoms[0].z}`),
    ).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: "向右旋转" }));
    expect(Number(root.getAttribute("data-yaw"))).not.toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "放大" }));
    expect(Number(root.getAttribute("data-zoom"))).toBeGreaterThan(1);
    fireEvent.click(screen.getByRole("button", { name: "重置视角" }));
    expect(root.getAttribute("data-yaw")).toBe("0");
    expect(root.getAttribute("data-zoom")).toBe("1");
    expect(atomTuples(container)).toHaveLength(ethanol.atoms.length);

    expect(container.querySelector("iframe")).toBeNull();
    expect(container.querySelectorAll('[data-free-view="frame"]')).toHaveLength(0);
    expect((window as unknown as Record<string, unknown>).__SEXTANS_DATA__).toBeUndefined();
    expect(container.innerHTML).not.toContain("__SEXTANS_DATA__");
  });

  it("restores the exact same 3D view from raw archive after refresh without host data", async () => {
    const ethanol = loadConformerSamples().ethanol.results[0].conformer!;
    const program = moleculeProgram(ethanol.atoms, ethanol.bonds);
    const live = await openWorkspace();
    await act(async () => {
      emitConformerQuery(live.emit, loadConformerSamples().ethanol);
      live.emit("interface.generated", interfaceEvent(program), "11-0");
    });
    await waitFor(() =>
      expect(live.container.querySelector('[data-molecule3d="root"]')).not.toBeNull(),
    );
    const liveTuples = atomTuples(live.container);
    const livePositions = atomPositions(live.container);
    live.unmount();
    cleanup();

    const restored = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue({
        status: ARCHIVE_STATUS,
        records: [
          archiveRecord({
            id: "r-query",
            sequence: 1,
            correlation_id: "call-props-3d",
            payload: {
              tool_call_id: "call-props-3d",
              tool_name: "compute_properties",
              status: "success",
              output: loadConformerSamples().ethanol,
            },
          }),
          archivedGenerateInterface(descriptorFor(program)),
        ],
      }),
    });
    await waitFor(() =>
      expect(restored.container.querySelector('[data-molecule3d="root"]')).not.toBeNull(),
    );
    expect(atomTuples(restored.container)).toEqual(liveTuples);
    expect(atomPositions(restored.container)).toEqual(livePositions);
    expect(restored.container.querySelector("iframe")).toBeNull();
    expect((window as unknown as Record<string, unknown>).__SEXTANS_DATA__).toBeUndefined();
  });

  it("shows Chinese explanation without schematic geometry for conformer_error and missing conformation", async () => {
    const { emit, container } = await openWorkspace();
    const failedConformer = {
      ...loadConformerSamples().ethanol.results[0],
      conformer: null,
      conformer_error: { code: "embedding_failed", message: "构象嵌入失败，未生成坐标" },
    };
    await act(async () => {
      emitConformerQuery(emit, {
        schema_version: "1",
        ok: true,
        results: [failedConformer],
      });
      emit(
        "interface.generated",
        interfaceEvent(moleculeProgram([], [], "构象嵌入失败，未生成坐标")),
        "11-0",
      );
    });
    await waitFor(() =>
      expect(container.querySelector('[data-molecule3d="empty"]')).not.toBeNull(),
    );
    expect(screen.getByText("构象嵌入失败，未生成坐标")).toBeVisible();
    expect(container.querySelectorAll("[data-molecule3d-atom]")).toHaveLength(0);
    expect(container.querySelectorAll("circle, polygon, path")).toHaveLength(0);
    expect(container.querySelector("iframe")).toBeNull();

    const second = await openWorkspace();
    await act(async () => {
      emitConformerQuery(second.emit, {
        schema_version: "1",
        ok: true,
        results: [{ ...failedConformer, conformer_error: null }],
      });
      second.emit(
        "interface.generated",
        {
          ...interfaceEvent("root = Col([view])\nview = Molecule3D([], [])"),
          interface_id: "call-iface-3d-b",
          tool_call_id: "call-iface-3d-b",
        },
        "21-0",
      );
    });
    await waitFor(() =>
      expect(second.container.querySelector('[data-molecule3d="empty"]')).not.toBeNull(),
    );
    expect(second.container.textContent).toContain("暂无可用的权威构象数据");
    expect(second.container.querySelectorAll("[data-molecule3d-atom]")).toHaveLength(0);
  });

  it("keeps native query display and Chinese reason when review hard-denies coordinate mismatch", async () => {
    const { emit, container } = await openWorkspace();
    const reason = "三维分子视图的构象坐标与来源查询记录中的权威构象不一致，请逐字转写来源结果中的原子与化学键";
    await act(async () => {
      emitConformerQuery(emit, loadConformerSamples().ethanol);
      emit(
        "review.decided",
        {
          tenant_id: "t1",
          tool_call_id: "call-iface-3d",
          tool_name: "generate_interface",
          mcp_server: "runtime",
          input: { descriptor: descriptorFor(moleculeProgram([], [])) },
          decision: "deny",
          reason,
          rule: "interface_conformer",
          code: "CONFORMER_COORDINATE_MISMATCH",
          review_mode: "auto",
          presentation: {
            decision: "deny",
            reason,
            rule: "interface_conformer",
            code: "CONFORMER_COORDINATE_MISMATCH",
            rule_tier: "hard_deny",
          },
        },
        "11-0",
      );
    });

    await waitFor(() => expect(screen.getByText(reason)).toBeVisible());
    expect(screen.getAllByText("已拒绝").length).toBeGreaterThan(0);
    expect(container.querySelectorAll('[data-molecule3d="root"]')).toHaveLength(0);
    expect(container.querySelectorAll("[data-molecule3d-atom]")).toHaveLength(0);
    const record = container.querySelector('[data-query-record="call-props-3d"]') as HTMLElement;
    expect(record).not.toBeNull();
    expect(record.getAttribute("data-query-record-display")).not.toBe("generated");
    expect((window as unknown as Record<string, unknown>).__SEXTANS_DATA__).toBeUndefined();
  });

  it("falls back to native read-only card when Molecule3D program fails strict validation", async () => {
    const { emit, container } = await openWorkspace();
    const invalidProgram =
      'root = Col([view])\nview = Molecule3D([{element: "C", x: "错误", y: 0, z: 0}], [])';
    await act(async () => {
      emitConformerQuery(emit, loadConformerSamples().ethanol);
      emit("interface.generated", interfaceEvent(invalidProgram), "11-0");
    });
    await waitFor(() =>
      expect(screen.getAllByText("此界面暂不可用，已降级为文字说明。").length).toBeGreaterThan(0),
    );
    const record = container.querySelector('[data-query-record="call-props-3d"]') as HTMLElement;
    expect(record).not.toBeNull();
    expect(record.getAttribute("data-query-record-display")).not.toBe("generated");
    expect(container.querySelectorAll("[data-molecule3d-atom]")).toHaveLength(0);
    expect(container.querySelector("iframe")).toBeNull();
  });
});
