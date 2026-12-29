import { act, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ApiClient,
  Artifact,
  HotNote,
  RawArchiveRecord,
  RawArchiveStatus,
  Session,
  SSEEvent,
  TeamBoard,
  User,
} from "@sextans/api-client";
import { Workspace } from "./components/Workspace";
import { FREE_VIEW_UNAVAILABLE_TEXT } from "./generative-ui/legacy/HtmlView";
import { FREE_VIEW_3D_EXAMPLE_PROGRAM } from "./generative-ui/legacy/fixture";
import { loadConformerSamples } from "./test/conformer-fixture";

const user: User = {
  id: "u1", tenant_id: "t1", username: "lin", display_name: "林工", role: "member",
};

const task: Session = {
  id: "s1", tenant_id: "t1", user_id: user.id, kind: "research_task", stage: null,
  title: "当前任务", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null, run_state: "idle", active_run_id: null,
};

const ARCHIVE_STATUS: RawArchiveStatus = {
  record_count: 2,
  archive: "complete",
  prompt_trimmed: false,
  raw_missing: false,
  last_sequence: 2,
  anomaly_count: 0,
};

function freeViewDescriptor(refs: string | string[], html = '<div id="out"></div><script>var d=window.__SEXTANS_DATA__;document.getElementById("out").textContent=d.records.length;</script>') {
  const dataRef = JSON.stringify(refs);
  const program = `root = Col([view])\nview = HtmlView(${JSON.stringify(html)}, ${dataRef}, 240, "数据视图")`;
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program,
  };
}

function descriptorForProgram(program: string) {
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program,
  };
}

function interfaceEventForProgram(program: string, interfaceId = "call-iface-3d") {
  return {
    tenant_id: "t1",
    interface_id: interfaceId,
    tool_call_id: interfaceId,
    descriptor: descriptorForProgram(program),
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    rule: "presentation_rules",
    code: null,
  };
}

function interfaceEventData(refs: string | string[]) {
  const descriptor = freeViewDescriptor(refs);
  return {
    tenant_id: "t1",
    interface_id: "call-iface",
    tool_call_id: "call-iface",
    descriptor,
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    rule: "presentation_rules",
    code: null,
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

function injectedData(container: HTMLElement): { refs: string[]; records: Array<{ ref: string; kind: string; id: string; data: Record<string, unknown> }> } {
  const frame = container.querySelector('[data-free-view="frame"]') as HTMLIFrameElement | null;
  expect(frame).not.toBeNull();
  const srcDoc = frame?.getAttribute("srcdoc") ?? "";
  const marker = "window.__SEXTANS_DATA__=";
  const start = srcDoc.indexOf(marker);
  expect(start).toBeGreaterThan(-1);
  const end = srcDoc.indexOf(";</script>", start);
  return JSON.parse(srcDoc.slice(start + marker.length, end));
}

function legacyInterfaceArchive(
  descriptor: ReturnType<typeof freeViewDescriptor>,
  interfaceId = "call-iface",
) {
  return {
    status: ARCHIVE_STATUS,
    records: [
      archiveRecord({
        id: `archive-${interfaceId}`,
        sequence: 1,
        correlation_id: interfaceId,
        payload: {
          tool_call_id: interfaceId,
          tool_name: "generate_interface",
          status: "success",
          output: {
            ok: true,
            interface_id: interfaceId,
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
      }),
    ],
  };
}

beforeEach(() => window.localStorage.clear());

describe("Workspace legacy free view archive replay", () => {
  it("injects the current task's archived query record before the model HTML and strips credentials", async () => {
    const { emit, container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue(
        legacyInterfaceArchive(freeViewDescriptor("query_record:call-q1")),
      ),
    });
    const output = {
      items: [{ name: "候选 A", logP: -0.31 }],
      token: "tok-secret-value",
      nested: { api_key: "sk-secret-value", authorization: "Bearer hidden", label: "可见" },
    };
    await act(async () => {
      emit(
        "tool_call.started",
        {
          tenant_id: "t1",
          tool_call_id: "call-q1",
          tool_name: "search_literature",
          mcp_server: "literature",
          input: { query: "候选 A" },
          review_result: "allow",
        },
        "20-0",
      );
      emit(
        "tool_call.completed",
        {
          tenant_id: "t1",
          tool_call_id: "call-q1",
          tool_name: "search_literature",
          status: "success",
          output,
          error: null,
          duration_ms: 5,
          review_result: "allow",
        },
        "20-1",
      );
    });
    await waitFor(() => expect(container.querySelector('[data-free-view="frame"]')).not.toBeNull());
    const injected = injectedData(container);
    expect(injected.refs).toEqual(["query_record:call-q1"]);
    expect(injected.records).toEqual([
      {
        ref: "query_record:call-q1",
        kind: "query_record",
        id: "call-q1",
        data: {
          tool_call_id: "call-q1",
          tool_name: "search_literature",
          service: "literature",
          output: { items: [{ name: "候选 A", logP: -0.31 }], nested: { label: "可见" } },
        },
      },
    ]);
    const srcDoc = container.querySelector('[data-free-view="frame"]')?.getAttribute("srcdoc") ?? "";
    expect(srcDoc).not.toContain("tok-secret-value");
    expect(srcDoc).not.toContain("sk-secret-value");
    expect(srcDoc).not.toContain("Bearer hidden");
    expect(srcDoc.indexOf("window.__SEXTANS_DATA__=")).toBeLessThan(srcDoc.indexOf('<div id="out">'));
  });

  it("injects multiple archived data refs from artifacts, the hot note and the team board", async () => {
    const { emit, container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue(
        legacyInterfaceArchive(
          freeViewDescriptor(["artifact:art-1", "hot_note:s1", "team_board:s1"]),
        ),
      ),
    });
    await act(async () => {
      emit(
        "artifact.created",
        {
          tenant_id: "t1",
          artifact_id: "art-1",
          artifact_type: "molecule_candidates",
          title: "候选分子",
          summary: "来自查询记录",
          payload: { candidates: [{ name: "候选 A", smiles: "CCO" }], private_key: "pk-secret" },
          refs: ["query_record:call-q1"],
          revision: 1,
        },
        "21-0",
      );
      emit(
        "memory.hot_note.updated",
        {
          version: 2,
          note: {
            revision_id: "rev-1",
            version: 2,
            tenant_id: "t1",
            session_id: "s1",
            content: {
              goal: "找到稳定候选",
              hotspots: ["溶解度"],
              hypotheses: [],
              retrieval_manual: "",
              source_refs: [],
              unresolved_questions: [],
            },
            content_sha256: "hash",
            created_at: "2026-01-01T00:00:00Z",
          },
        },
        "21-1",
      );
      emit(
        "team.board.updated",
        {
          task: {
            id: "team-task-1",
            version: 1,
            title: "验证候选 A",
            status: "ready",
            detail: "复现实验",
            assignee_actor_id: "teammate:1",
            creator_actor_id: "main",
            dependencies: [],
            created_at: "2026-01-01T00:00:00Z",
          },
        },
        "21-2",
      );
    });
    await waitFor(() => expect(container.querySelector('[data-free-view="frame"]')).not.toBeNull());
    const injected = injectedData(container);
    expect(injected.refs).toEqual(["artifact:art-1", "hot_note:s1", "team_board:s1"]);
    expect(injected.records.map((record) => record.kind)).toEqual([
      "artifact",
      "hot_note",
      "team_board",
    ]);
    const artifact = injected.records[0].data;
    expect(artifact.title).toBe("候选分子");
    expect(artifact.payload).toEqual({ candidates: [{ name: "候选 A", smiles: "CCO" }] });
    expect(injected.records[1].data).toMatchObject({
      session_id: "s1",
      version: 2,
      content: { goal: "找到稳定候选" },
    });
    expect(injected.records[2].data).toMatchObject({
      tasks: [{ id: "team-task-1", title: "验证候选 A" }],
    });
    const srcDoc = container.querySelector('[data-free-view="frame"]')?.getAttribute("srcdoc") ?? "";
    expect(srcDoc).not.toContain("pk-secret");
  });

  it.each([
    ["missing query record", "query_record:missing"],
    ["cross-task hot note id", "hot_note:other-session"],
  ])("shows the unavailable placeholder without an iframe for %s", async (_label, ref) => {
    const { container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue(legacyInterfaceArchive(freeViewDescriptor(ref))),
    });
    expect(await screen.findByText(FREE_VIEW_UNAVAILABLE_TEXT)).toBeVisible();
    expect(container.querySelector("iframe")).toBeNull();
  });

  it.each([
    ["malformed reference", "q1"],
    ["unknown kind", "table:q1"],
  ])("degrades the archived interface without an iframe for %s", async (_label, ref) => {
    const { container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue(legacyInterfaceArchive(freeViewDescriptor(ref))),
    });
    expect(await screen.findByText("此界面暂不可用，已降级为文字说明。")).toBeVisible();
    expect(container.querySelector("iframe")).toBeNull();
  });

  it("rejects an archived artifact reference from another tenant", async () => {
    const { emit, container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue(
        legacyInterfaceArchive(freeViewDescriptor("artifact:art-other")),
      ),
    });
    await act(async () => {
      emit(
        "artifact.created",
        {
          tenant_id: "t2",
          artifact_id: "art-other",
          artifact_type: "molecule_candidates",
          title: "其他租户产物",
          summary: "",
          payload: { candidates: [] },
          refs: [],
          revision: 1,
        },
        "23-0",
      );
    });
    expect(await screen.findByText(FREE_VIEW_UNAVAILABLE_TEXT)).toBeVisible();
    expect(container.querySelector("iframe")).toBeNull();
  });

  it("streams a real authoritative conformer into an archived 3D free view without inline coordinates", async () => {
    const { emit, container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue(
        legacyInterfaceArchive(descriptorForProgram(FREE_VIEW_3D_EXAMPLE_PROGRAM)),
      ),
    });
    const ethanol = loadConformerSamples().ethanol;
    await act(async () => {
      emit(
        "tool_call.started",
        {
          tenant_id: "t1",
          tool_call_id: "call-3d",
          tool_name: "compute_properties",
          mcp_server: "properties",
          input: { smiles: ["CCO"], properties: ["molecular_weight", "logp"], include_conformer: true },
          review_result: "allow",
        },
        "30-0",
      );
      emit(
        "tool_call.completed",
        {
          tenant_id: "t1",
          tool_call_id: "call-3d",
          tool_name: "compute_properties",
          status: "success",
          output: ethanol,
          error: null,
          duration_ms: 12,
          review_result: "allow",
        },
        "30-1",
      );
    });
    await waitFor(() => expect(container.querySelector('[data-free-view="frame"]')).not.toBeNull());
    const injected = injectedData(container);
    expect(injected.refs).toEqual(["query_record:call-3d"]);
    expect(injected.records[0].data).toMatchObject({
      tool_call_id: "call-3d",
      tool_name: "compute_properties",
      service: "properties",
    });
    expect(injected.records[0].data.output).toEqual(ethanol);
    const srcDoc = container.querySelector('[data-free-view="frame"]')?.getAttribute("srcdoc") ?? "";
    expect(srcDoc).toContain("https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js");
    expect(srcDoc).toContain('"method":"rdkit-etkdg-v3-mmff94"');
    expect(srcDoc).toContain('"seed":98859589');
    expect((window as unknown as Record<string, unknown>).__SEXTANS_DATA__).toBeUndefined();
    const modelHtml = srcDoc.slice(srcDoc.lastIndexOf("<div id='viewer'"));
    for (const atom of ethanol.results[0].conformer!.atoms) {
      expect(modelHtml).not.toContain(String(atom.x));
      expect(modelHtml).not.toContain(String(atom.y));
      expect(modelHtml).not.toContain(String(atom.z));
    }
    expect(modelHtml).not.toContain("CCO");
  });

  it("restores the archived conformer from the tool-result envelope after refresh", async () => {
    const ethanol = loadConformerSamples().ethanol;
    const archivedQuery = archiveRecord({
      id: "r1",
      sequence: 1,
      correlation_id: "call-3d",
      payload: {
        tool_call_id: "call-3d",
        tool_name: "compute_properties",
        status: "success",
        output: {
          schema_version: "mcp.tool-result.v1",
          data: ethanol,
          declarations: [
            {
              type: "memory.index.suggested",
              reason: "保留可复现的确定性物性计算依据",
              summary: ethanol.summary,
              tags: ["properties", "deterministic"],
              operation: { tool_name: "compute_properties" },
            },
          ],
        },
      },
    });
    const archivedInterface = archiveRecord({
      id: "r2",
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
          descriptor: descriptorForProgram(FREE_VIEW_3D_EXAMPLE_PROGRAM),
          presentation: {
            decision: "allow",
            reason: "界面描述符合受控组件与确定性要求",
            rule: "presentation_rules",
            code: null,
          },
        },
      },
    });
    const { container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue({
        status: ARCHIVE_STATUS,
        records: [archivedQuery, archivedInterface],
      }),
      listArtifacts: vi.fn().mockResolvedValue([]),
      getHotNote: vi.fn().mockResolvedValue({ ok: true, schema_version: "1", session_id: "s1", version: 0, note: null }),
      getTeamBoard: vi.fn().mockResolvedValue({ tasks: [], messages: [] }),
    });
    await waitFor(() => expect(container.querySelector('[data-free-view="frame"]')).not.toBeNull());
    const injected = injectedData(container);
    expect(injected.refs).toEqual(["query_record:call-3d"]);
    expect(injected.records[0].data).toMatchObject({
      tool_call_id: "call-3d",
      tool_name: "compute_properties",
      output: ethanol,
    });
    expect(injected.records[0].data).not.toHaveProperty("declarations");
    const srcDoc = container.querySelector('[data-free-view="frame"]')?.getAttribute("srcdoc") ?? "";
    expect(srcDoc).toContain('"seed":98859589');
    expect(srcDoc).toContain('"x":-0.8595');
  });

  it("resolves refs after refresh from the raw archive and projections", async () => {
    const descriptor = freeViewDescriptor([
      "query_record:call-q1",
      "artifact:art-1",
      "hot_note:s1",
      "team_board:s1",
    ]);
    const archivedInterface = archiveRecord({
      id: "r2",
      sequence: 2,
      correlation_id: "call-iface",
      payload: {
        tool_call_id: "call-iface",
        tool_name: "generate_interface",
        status: "success",
        output: {
          ok: true,
          interface_id: "call-iface",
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
    });
    const archivedQuery = archiveRecord({
      id: "r1",
      sequence: 1,
      correlation_id: "call-q1",
      payload: {
        tool_call_id: "call-q1",
        tool_name: "search_literature",
        status: "success",
        output: { items: [{ name: "刷新后候选", logP: -0.5 }], api_key: "sk-archived-secret" },
      },
    });
    const archive = {
      status: ARCHIVE_STATUS,
      records: [archivedQuery, archivedInterface],
    };
    const artifact: Artifact = {
      id: "art-1",
      tenant_id: "t1",
      session_id: "s1",
      artifact_type: "molecule_candidates",
      title: "刷新后产物",
      summary: "",
      payload: { candidates: [{ name: "候选 B" }] },
      refs: [],
      revision: 1,
      status: "approved",
      created_at: "2026-01-01T00:00:00Z",
      object_key: "objects/art-1",
    };
    const hotNote: HotNote = {
      ok: true,
      schema_version: "1",
      session_id: "s1",
      version: 3,
      note: {
        revision_id: "rev-3",
        version: 3,
        tenant_id: "t1",
        session_id: "s1",
        content: {
          goal: "刷新目标",
          hotspots: [],
          hypotheses: [],
          retrieval_manual: "",
          source_refs: [],
          unresolved_questions: [],
        },
        content_sha256: "hash",
        created_at: "2026-01-01T00:00:00Z",
        author_id: "main",
        previous_sha256: null,
        provenance: "agent_summary",
        schema_version: "1",
      },
    };
    const board: TeamBoard = {
      tasks: [],
      messages: [],
    };
    const { container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue(archive),
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
      getHotNote: vi.fn().mockResolvedValue(hotNote),
      getTeamBoard: vi.fn().mockResolvedValue(board),
    });
    await waitFor(() => expect(container.querySelector('[data-free-view="frame"]')).not.toBeNull());
    const injected = injectedData(container);
    expect(injected.refs).toEqual([
      "query_record:call-q1",
      "artifact:art-1",
      "hot_note:s1",
      "team_board:s1",
    ]);
    expect(injected.records[0].data).toMatchObject({
      tool_call_id: "call-q1",
      tool_name: "search_literature",
      output: { items: [{ name: "刷新后候选", logP: -0.5 }] },
    });
    expect(injected.records[1].data).toMatchObject({ id: "art-1", title: "刷新后产物" });
    expect(injected.records[2].data).toMatchObject({ version: 3, content: { goal: "刷新目标" } });
    const srcDoc = container.querySelector('[data-free-view="frame"]')?.getAttribute("srcdoc") ?? "";
    expect(srcDoc).not.toContain("sk-archived-secret");
    expect(srcDoc).not.toContain("objects/art-1");
  });
});

describe("Workspace new interface free view retirement", () => {
  it("never mounts an iframe, resolves dataRef or creates __SEXTANS_DATA__ for live HtmlView events", async () => {
    const { emit, container } = await openWorkspace();
    const output = { items: [{ name: "候选 A", logP: -0.31 }], api_key: "sk-live-secret" };
    await act(async () => {
      emit(
        "tool_call.completed",
        {
          tenant_id: "t1",
          tool_call_id: "call-q1",
          tool_name: "search_literature",
          mcp_server: "literature",
          status: "success",
          output,
          error: null,
          duration_ms: 5,
          review_result: "allow",
        },
        "50-0",
      );
      emit("interface.generated", interfaceEventData("query_record:call-q1"), "50-1");
      emit(
        "interface.generated",
        interfaceEventForProgram(
          'root = Col([Text(dataRef("query_record:call-q1"))])',
          "iface-dataref",
        ),
        "50-2",
      );
    });

    await screen.findAllByText("此界面暂不可用，已降级为文字说明。");
    expect(container.querySelector("iframe")).toBeNull();
    expect(container.innerHTML).not.toContain("window.__SEXTANS_DATA__=");
    expect((window as unknown as Record<string, unknown>).__SEXTANS_DATA__).toBeUndefined();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
