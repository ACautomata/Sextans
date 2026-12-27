import { act, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ApiClient,
  Artifact,
  HotNote,
  MemoryIndexRevision,
  RawArchiveRecord,
  RawArchiveStatus,
  Session,
  SSEEvent,
  TeamBoard,
  User,
} from "@sextans/api-client";
import { Workspace } from "./components/Workspace";
import { GENERATED_INTERFACE_FALLBACK_TEXT } from "./generative-ui/GeneratedInterface";

const user: User = {
  id: "u1", tenant_id: "t1", username: "lin", display_name: "林工", role: "member",
};

const task: Session = {
  id: "s1", tenant_id: "t1", user_id: user.id, kind: "research_task", stage: null,
  title: "当前任务", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null, run_state: "idle", active_run_id: null,
};

function freeViewProgram(refs: string | string[], title: string) {
  const html = '<div id="out"></div><script>var d=window.__SEXTANS_DATA__;document.getElementById("out").textContent=d.records.length;</script>';
  const dataRef = JSON.stringify(refs);
  return `root = Col([title, view])\ntitle = Title(${JSON.stringify(title)})\nview = HtmlView(${JSON.stringify(html)}, ${dataRef}, 240, "权威数据")`;
}

function surfaceDescriptor(surface: string, refs: string | string[], title = "生成明细") {
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    surface,
    program: freeViewProgram(refs, title),
  };
}

function interfaceEventData(
  surface: string,
  refs: string | string[],
  overrides: Record<string, unknown> = {},
) {
  return {
    tenant_id: "t1",
    interface_id: `iface-${surface}`,
    tool_call_id: `call-${surface}`,
    descriptor: surfaceDescriptor(surface, refs),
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
    author_id: "u1",
    previous_sha256: null,
    provenance: "agent_summary",
    schema_version: "1",
    content: {
      goal: "固定热点目标",
      hotspots: ["固定热点"],
      hypotheses: ["固定假设"],
      retrieval_manual: "固定手册",
      source_refs: ["raw-1"],
      unresolved_questions: ["固定未决问题"],
    },
    content_sha256: "hash",
    created_at: "2026-01-01T00:00:00Z",
  },
};


const memoryIndex: MemoryIndexRevision = {
  schema_version: "1",
  index_id: "idx-1",
  tenant_id: "t1",
  session_id: "s1",
  version: 2,
  idempotency_key: "idem-secret",
  reason: "固定记忆原因",
  summary: "固定记忆摘要",
  tags: ["validation"],
  record_refs: [
    { record_id: "raw-1", kind: "domain.validation.completed", sequence: 8, sha256: "a".repeat(64), role: "member" },
  ],
  content_sha256: "b".repeat(64),
  user_id: "u1",
  actor_id: "main",
  actor_kind: "main_assistant",
  actor_role: "member",
  created_at: "2026-01-01T00:00:00Z",
  provenance: "agent_summary",
};

const board: TeamBoard = {
  tasks: [
    {
      id: "task-1",
      research_task_id: "s1",
      parent_task_id: null,
      title: "核对证据",
      detail: "核对成膜添加剂独立证据",
      creator_actor_id: "main",
      assignee_actor_id: "teammate:tm1",
      status: "completed",
      dependencies: [],
      result: "含硫添加剂更稳定",
      blocked_reason: null,
      error: null,
      record_refs: [],
      version: 2,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    },
  ],
  messages: [
    {
      id: "msg-1",
      research_task_id: "s1",
      task_id: "task-1",
      sender_actor_id: "teammate:tm1",
      recipient_actor_id: "main",
      content: "独立结论已写入共享任务",
      causal_id: null,
      correlation_id: "task-1",
      record_refs: [],
      created_at: "2026-01-01T00:00:00Z",
    },
  ],
};

const artifact: Artifact = {
  id: "art-1",
  tenant_id: "t1",
  session_id: "s1",
  artifact_type: "molecule_candidates",
  title: "候选分子",
  summary: "固定产物摘要",
  payload: {
    candidates: [
      { molecule_id: "M-001", name: "候选 A", smiles: "CCO", rank: 1, properties: {}, rationale: "成膜" },
    ],
  },
  refs: [],
  revision: 1,
  status: "pending_review",
  object_key: "objects/art-1",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: null,
  supersedes_artifact_id: null,
  validation_state: "failed",
  validation_report: {
    status: "failed",
    scope: { covered: ["valence"] },
    violations: [{ code: "v1", message: "锂盐超量" }],
  },
};

function emitReview(
  emit: (type: SSEEvent["type"], data: SSEEvent["data"], cursor: string) => void,
  { callId, toolName, server, input, output, base }: {
    callId: string;
    toolName: string;
    server: string;
    input: Record<string, unknown>;
    output?: Record<string, unknown>;
    base: number;
  },
) {
  emit("review.decided", {
    tenant_id: "t1",
    tool_call_id: callId,
    tool_name: toolName,
    mcp_server: server,
    input,
    decision: "allow",
    reason: "常规查询，符合当前任务范围",
    rule: "classifier",
    review_mode: "auto",
  }, `${base}-0`);
  emit("tool_call.started", {
    tenant_id: "t1",
    tool_call_id: callId,
    tool_name: toolName,
    mcp_server: server,
    input,
    review_result: "allow",
  }, `${base}-1`);
  emit("tool_call.completed", {
    tenant_id: "t1",
    tool_call_id: callId,
    tool_name: toolName,
    mcp_server: server,
    status: "success",
    output: output ?? {},
    error: null,
    duration_ms: 12,
    review_result: "allow",
  }, `${base}-2`);
}


const ARCHIVE_STATUS: RawArchiveStatus = {
  record_count: 5,
  archive: "complete",
  prompt_trimmed: false,
  raw_missing: false,
  last_sequence: 5,
  anomaly_count: 0,
};

function archiveRecord(overrides: Partial<RawArchiveRecord>): RawArchiveRecord {
  return {
    id: "r1",
    tenant_id: "t1",
    session_id: "s1",
    user_id: "u1",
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

function archivedInterfaceRecord(
  id: string,
  sequence: number,
  interfaceId: string,
  descriptor: Record<string, unknown>,
): RawArchiveRecord {
  return archiveRecord({
    id,
    sequence,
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
  });
}

function allInjectedData(container: HTMLElement) {
  return Array.from(container.querySelectorAll('[data-free-view="frame"]')).map((node) => {
    const srcDoc = node.getAttribute("srcdoc") ?? "";
    const marker = "window.__SEXTANS_DATA__=";
    const start = srcDoc.indexOf(marker);
    expect(start).toBeGreaterThan(-1);
    const end = srcDoc.indexOf(";</script>", start);
    return JSON.parse(srcDoc.slice(start + marker.length, end)) as {
      refs: string[];
      records: Array<{ ref: string; kind: string; id: string; data: Record<string, unknown> }>;
    };
  });
}

beforeEach(() => window.localStorage.clear());

describe("Workspace context and collaboration surfaces", () => {
  it("renders the hot note detail surface from authoritative data while keeping native metadata and source links", async () => {
    const { emit, container } = await openWorkspace({
      getHotNote: vi.fn().mockResolvedValue(hotNote),
    });
    expect(await screen.findByText("固定热点目标")).toBeVisible();
    await act(async () => {
      emit("interface.generated", interfaceEventData("hot_note", "hot_note:s1", {
        descriptor: surfaceDescriptor("hot_note", "hot_note:s1", "热点生成界面"),
      }), "30-0");
    });
    expect(await screen.findByText("热点生成界面")).toBeVisible();
    // The fixed detail body is replaced by the generated detail...
    expect(screen.queryByText("固定热点目标")).not.toBeInTheDocument();
    expect(screen.queryByText("固定热点")).not.toBeInTheDocument();
    // ...while native revision metadata and source links stay visible.
    expect(screen.getByText("版本 3")).toBeVisible();
    expect(screen.getByText("作者：u1")).toBeVisible();
    expect(screen.getByText("修订 rev-3")).toBeVisible();
    const link = screen.getByRole("link", { name: "原始事实 #1" });
    expect(link).toHaveAttribute("href", "/api/sessions/s1/raw-records/raw-1");
    const injected = injectedData(container);
    expect(injected.refs).toEqual(["hot_note:s1"]);
    expect(injected.records[0]).toMatchObject({
      ref: "hot_note:s1",
      kind: "hot_note",
      id: "s1",
      data: { session_id: "s1", version: 3, content: { goal: "固定热点目标" } },
    });
  });

  it("degrades the hot note surface to the existing fixed display when a downgrade arrives", async () => {
    const { emit, container } = await openWorkspace({
      getHotNote: vi.fn().mockResolvedValue(hotNote),
    });
    expect(await screen.findByText("固定热点目标")).toBeVisible();
    await act(async () => {
      emit("interface.generated", interfaceEventData("hot_note", "hot_note:s1", {
        interface_id: "iface-hot-downgrade",
        decision: "downgrade",
        reason: "本轮内容不适合完整渲染，已降级为文字说明",
        rule: "presentation_classifier",
      }), "31-0");
    });
    expect(await screen.findByText("本轮内容不适合完整渲染，已降级为文字说明")).toBeVisible();
    expect(screen.getByText("固定热点目标")).toBeVisible();
    expect(screen.getByText("固定热点")).toBeVisible();
    const fallback = container.querySelector('[data-generated-surface="hot_note"][data-surface-state="fallback"]');
    expect(fallback).not.toBeNull();
    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
  });


  it("renders the memory index detail surface and keeps original fact links", async () => {
    const { emit, container } = await openWorkspace({
      listMemoryIndexes: vi.fn().mockResolvedValue([memoryIndex]),
    });
    expect(await screen.findByText("固定记忆摘要")).toBeVisible();
    await act(async () => {
      emit("interface.generated", interfaceEventData("memory_index", "memory_index:s1", {
        interface_id: "iface-memory",
        tool_call_id: "call-memory",
        descriptor: surfaceDescriptor("memory_index", "memory_index:s1", "记忆索引生成界面"),
      }), "32-0");
    });
    expect(await screen.findByText("记忆索引生成界面")).toBeVisible();
    expect(screen.queryByText("固定记忆摘要")).not.toBeInTheDocument();
    expect(screen.queryByText("固定记忆原因")).not.toBeInTheDocument();
    const link = screen.getByRole("link", { name: "原始事实 #8" });
    expect(link).toHaveAttribute("href", "/api/sessions/s1/raw-records/raw-1");
    const injected = injectedData(container);
    expect(injected.refs).toEqual(["memory_index:s1"]);
    expect(injected.records[0]).toMatchObject({
      ref: "memory_index:s1",
      kind: "memory_index",
      id: "s1",
      data: {
        session_id: "s1",
        indexes: [{ index_id: "idx-1", version: 2, reason: "固定记忆原因", summary: "固定记忆摘要" }],
      },
    });
    const rendered = injected.records[0].data.indexes as Array<Record<string, unknown>>;
    expect(rendered[0]).not.toHaveProperty("user_id");
    expect(rendered[0]).not.toHaveProperty("idempotency_key");
    expect(rendered[0]).not.toHaveProperty("tenant_id");
    const srcDoc = container.querySelector('[data-free-view="frame"]')?.getAttribute("srcdoc") ?? "";
    expect(srcDoc).not.toContain("idem-secret");
  });

  it("falls back to the fixed memory index list when the binding is another task", async () => {
    const { emit, container } = await openWorkspace({
      listMemoryIndexes: vi.fn().mockResolvedValue([memoryIndex]),
    });
    expect(await screen.findByText("固定记忆摘要")).toBeVisible();
    await act(async () => {
      emit("interface.generated", interfaceEventData("memory_index", "memory_index:other", {
        descriptor: surfaceDescriptor("memory_index", "memory_index:other", "错误任务记忆界面"),
      }), "33-0");
    });
    const memorySection = screen.getByRole("region", { name: "语义记忆索引" });
    await waitFor(() => expect(memorySection.querySelector('[data-surface-state="fallback"]')).not.toBeNull());
    expect(screen.getByText("固定记忆摘要")).toBeVisible();
    expect(screen.queryByText("错误任务记忆界面")).not.toBeInTheDocument();
    expect(container.querySelector("iframe")).toBeNull();
  });

  it("replaces native timeline cards with the activity timeline surface while keeping native failure alerts", async () => {
    const { emit, container } = await openWorkspace({
      getTeamBoard: vi.fn().mockResolvedValue(board),
    });
    const timeline = await screen.findByRole("region", { name: "统一事件流" });
    expect(within(timeline).getByText("团队任务更新")).toBeVisible();
    await act(async () => {
      emit("error", {
        tenant_id: "t1",
        code: "operation_failed",
        message: "核验服务超时",
        actor_kind: "main_assistant",
        actor_id: "main",
      }, "34-0");
      emit("interface.generated", interfaceEventData("activity_timeline", "activity_timeline:s1", {
        interface_id: "iface-activity",
        tool_call_id: "call-activity",
        descriptor: surfaceDescriptor("activity_timeline", "activity_timeline:s1", "活动时间线生成界面"),
      }), "34-1");
    });
    expect(await within(timeline).findByText("活动时间线生成界面")).toBeVisible();
    // The generated timeline replaces native activity cards (not additive)...
    expect(within(timeline).queryByText("团队任务更新")).not.toBeInTheDocument();
    expect(timeline.querySelectorAll(".activity-card")).toHaveLength(1);
    expect(timeline.querySelector(".activity-card")).toHaveClass("activity-failure");
    // ...while native failure alerts remain visible.
    expect(within(timeline).getByText("核验服务超时")).toBeVisible();
    expect(within(timeline).getByText("核验服务超时")).toHaveAttribute("role", "alert");
    const injected = injectedData(container);
    expect(injected.refs).toEqual(["activity_timeline:s1"]);
    expect(injected.records[0]).toMatchObject({ kind: "activity_timeline", id: "s1" });
    const entries = (injected.records[0].data as { entries: Array<Record<string, unknown>> }).entries;
    expect(entries.some((entry) => entry.title === "团队任务更新" && entry.kind === "team")).toBe(true);
    expect(entries.some((entry) => entry.kind === "failure" && entry.detail === "核验服务超时")).toBe(true);
    expect(JSON.stringify(entries)).not.toContain('"raw"');
  });

  it("replaces native team board detail with the generated surface while keeping native status badges and adjustment form", async () => {
    const { emit, container } = await openWorkspace({
      getTeamBoard: vi.fn().mockResolvedValue(board),
    });
    const team = await screen.findByRole("region", { name: "协作者团队" });
    expect(within(team).getByText("已完成")).toBeVisible();
    expect(within(team).getByLabelText("请求主助手调整任务")).toBeVisible();
    await act(async () => {
      emit("interface.generated", interfaceEventData("team_board", "team_board:s1", {
        interface_id: "iface-board",
        tool_call_id: "call-board",
        descriptor: surfaceDescriptor("team_board", "team_board:s1", "团队看板生成界面"),
      }), "35-0");
    });
    expect(await within(team).findByText("团队看板生成界面")).toBeVisible();
    // The generated board replaces native task/message detail (not additive)...
    expect(within(team).getByText("核对证据")).toBeVisible();
    expect(within(team).getByText("已完成")).toBeVisible();
    expect(within(team).queryByText("含硫添加剂更稳定")).not.toBeInTheDocument();
    expect(within(team).queryByText("核对成膜添加剂独立证据")).not.toBeInTheDocument();
    expect(within(team).queryByLabelText("团队消息")).not.toBeInTheDocument();
    // ...while native task status badge, structural controls and adjustment form stay native.
    expect(within(team).getByLabelText("请求主助手调整任务")).toBeVisible();
    expect(within(team).getByLabelText("调整目标")).toBeVisible();
    const injected = injectedData(container);
    expect(injected.refs).toEqual(["team_board:s1"]);
    expect(injected.records[0]).toMatchObject({
      kind: "team_board",
      id: "s1",
      data: { tasks: [{ id: "task-1", title: "核对证据", status: "completed" }] },
    });
  });

  it("replaces native query detail with the review detail surface while keeping native review conclusions and validation status", async () => {
    const { emit, container } = await openWorkspace();
    await act(async () => {
      emitReview(emit, {
        callId: "call-q",
        toolName: "search_compounds",
        server: "compound",
        input: { query: "碳酸乙烯酯", top_k: 5 },
        output: {
          ok: true,
          summary: "固定查询摘要",
          items: [{ compound_id: "c1", name: "碳酸乙烯酯" }],
          validation: {
            status: "failed",
            scope: { covered: ["compound.exists"] },
            violations: [{ code: "v1", message: "查询结构异常" }],
          },
        },
        base: 36,
      });
      emit("interface.generated", interfaceEventData("review_detail", "review_record:s1", {
        interface_id: "iface-review",
        tool_call_id: "call-review",
        descriptor: surfaceDescriptor("review_detail", "review_record:s1", "审核明细生成界面"),
      }), "36-3");
    });
    expect(await screen.findByText("审核明细生成界面")).toBeVisible();
    // Native review conclusion and deterministic validation status remain.
    expect(screen.getByText("自动审核")).toBeVisible();
    expect(screen.getByText("已放行")).toBeVisible();
    expect(screen.getByText("领域服务返回成功，领域核验未通过")).toBeVisible();
    // The generated review detail replaces native query record detail (not additive).
    expect(screen.queryByText("固定查询摘要")).not.toBeInTheDocument();
    expect(screen.queryByText("化合物检索")).not.toBeInTheDocument();
    expect(container.querySelector('[data-query-record="call-q"]')).toBeNull();
    const injected = injectedData(container);
    expect(injected.refs).toEqual(["review_record:s1"]);
    expect(injected.records[0]).toMatchObject({
      ref: "review_record:s1",
      kind: "review_record",
      id: "s1",
      data: {
        session_id: "s1",
        reviews: [
          {
            tool_call_id: "call-q",
            tool_name: "search_compounds",
            service: "compound",
            decision: "allow",
            reason: "常规查询，符合当前任务范围",
            status: "success",
            output: { ok: true, summary: "固定查询摘要" },
          },
        ],
      },
    });
  });

  it("replaces native validation details with the validation detail surface while keeping native validation conclusions", async () => {
    const { emit, container } = await openWorkspace({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    expect(await screen.findByText("探索记录，不能确认为正式候选")).toBeVisible();
    await act(async () => {
      emitReview(emit, {
        callId: "call-v",
        toolName: "validate_formulation",
        server: "formulation",
        input: { formula: "测试配方" },
        output: {
          ok: true,
          formula: "测试配方",
          validation: {
            status: "failed",
            scope: { covered: ["valence"] },
            violations: [{ code: "v1", message: "锂盐超量" }],
          },
        },
        base: 37,
      });
      emit("interface.generated", interfaceEventData("validation_detail", "validation_report:s1", {
        interface_id: "iface-validation",
        tool_call_id: "call-validation",
        descriptor: surfaceDescriptor("validation_detail", "validation_report:s1", "核验明细生成界面"),
      }), "37-3");
    });
    expect(await screen.findByText("核验明细生成界面")).toBeVisible();
    // Native deterministic conclusions from both query records and artifacts remain.
    expect(screen.getByText("领域服务返回成功，领域核验未通过")).toBeVisible();
    expect(screen.getByText("探索记录，不能确认为正式候选")).toBeVisible();
    expect(screen.getAllByText(/领域核验/).length).toBeGreaterThan(0);
    // Native detail bodies are replaced by the generated validation detail (not additive).
    expect(screen.queryByText(/锂盐超量/)).not.toBeInTheDocument();
    expect(container.querySelector(".query-validation-issues")).toBeNull();
    expect(container.querySelector(".artifact-validation-issues")).toBeNull();
    const injected = injectedData(container);
    expect(injected.refs).toEqual(["validation_report:s1"]);
    const data = injected.records[0].data as {
      artifacts: Array<Record<string, unknown>>;
      query_records: Array<Record<string, unknown>>;
    };
    expect(data.artifacts[0]).toMatchObject({
      id: "art-1",
      validation_state: "failed",
      validation_report: { status: "failed" },
    });
    expect(data.artifacts[0]).not.toHaveProperty("object_key");
    expect(data.query_records[0]).toMatchObject({
      tool_call_id: "call-v",
      tool_name: "validate_formulation",
      service: "formulation",
      validation: { status: "failed" },
    });
  });


  it("restores detail surfaces and their authoritative data from the raw archive after refresh", async () => {
    const records = [
      archivedInterfaceRecord("r-arch-hot", 1, "iface-arch-hot", surfaceDescriptor("hot_note", "hot_note:s1", "归档热点界面")),
      archivedInterfaceRecord("r-arch-memory", 2, "iface-arch-memory", surfaceDescriptor("memory_index", "memory_index:s1", "归档记忆界面")),
      archivedInterfaceRecord("r-arch-validation", 3, "iface-arch-validation", surfaceDescriptor("validation_detail", "validation_report:s1", "归档核验界面")),
      archiveRecord({
        id: "r-arch-review",
        sequence: 4,
        kind: "review.decided",
        correlation_id: "call-v",
        payload: {
          tool_call_id: "call-v",
          tool_name: "validate_formulation",
          mcp_server: "formulation",
          input: { formula: "归档配方" },
          decision: "allow",
          reason: "常规查询，符合当前任务范围",
          rule: "classifier",
          review_mode: "auto",
        },
      }),
      archiveRecord({
        id: "r-arch-tool",
        sequence: 5,
        correlation_id: "call-v",
        payload: {
          tool_call_id: "call-v",
          tool_name: "validate_formulation",
          status: "success",
          duration_ms: 9,
          output: {
            ok: true,
            formula: "归档配方",
            validation: {
              status: "failed",
              scope: { covered: ["valence"] },
              violations: [{ code: "v1", message: "锂盐超量" }],
            },
          },
        },
      }),
    ];
    const { container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue({ status: ARCHIVE_STATUS, records }),
      getHotNote: vi.fn().mockResolvedValue(hotNote),
      listMemoryIndexes: vi.fn().mockResolvedValue([memoryIndex]),
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    expect(await screen.findByText("归档热点界面")).toBeVisible();
    expect(await screen.findByText("归档记忆界面")).toBeVisible();
    expect(await screen.findByText("归档核验界面")).toBeVisible();
    // Native metadata and validation conclusions still come from projections.
    expect(screen.getByText("版本 3")).toBeVisible();
    expect(screen.getByText("探索记录，不能确认为正式候选")).toBeVisible();
    const injected = allInjectedData(container);
    const byKind = new Map(
      injected.flatMap((data) => data.records).map((record) => [record.kind, record]),
    );
    expect(byKind.get("hot_note")).toMatchObject({
      ref: "hot_note:s1",
      data: { session_id: "s1", version: 3, content: { goal: "固定热点目标" } },
    });
    expect(byKind.get("memory_index")).toMatchObject({
      ref: "memory_index:s1",
      data: { indexes: [{ index_id: "idx-1", summary: "固定记忆摘要" }] },
    });
    expect(byKind.get("validation_report")).toMatchObject({
      ref: "validation_report:s1",
      data: {
        artifacts: [{ id: "art-1", validation_state: "failed" }],
        query_records: [{ tool_call_id: "call-v", validation: { status: "failed" } }],
      },
    });
  });

  it("keeps detail surfaces out of the message stream and isolated from each other", async () => {
    const { emit } = await openWorkspace({
      getHotNote: vi.fn().mockResolvedValue(hotNote),
      listMemoryIndexes: vi.fn().mockResolvedValue([memoryIndex]),
    });
    await screen.findByText("固定热点目标");
    await act(async () => {
      emit("interface.generated", interfaceEventData("hot_note", "hot_note:s1", {
        interface_id: "iface-hot",
        tool_call_id: "call-hot",
        descriptor: surfaceDescriptor("hot_note", "hot_note:s1", "热点生成界面"),
      }), "38-0");
      emit("interface.generated", interfaceEventData("memory_index", "memory_index:s1", {
        interface_id: "iface-memory",
        tool_call_id: "call-memory",
        descriptor: surfaceDescriptor("memory_index", "memory_index:s1", "记忆索引生成界面"),
      }), "38-1");
      emit("interface.generated", interfaceEventData("message", "hot_note:s1", {
        interface_id: "iface-message",
        tool_call_id: "call-message",
        descriptor: surfaceDescriptor("message", "hot_note:s1", "消息流生成界面"),
      }), "38-2");
    });
    expect(await screen.findByText("热点生成界面")).toBeVisible();
    expect(await screen.findByText("记忆索引生成界面")).toBeVisible();
    expect(await screen.findByText("消息流生成界面")).toBeVisible();
    const messageStream = screen.getByRole("region", { name: "消息流" });
    expect(within(messageStream).getByText("消息流生成界面")).toBeVisible();
    expect(within(messageStream).queryByText("热点生成界面")).toBeNull();
    expect(within(messageStream).queryByText("记忆索引生成界面")).toBeNull();
    const hotSection = screen.getByRole("region", { name: "热点笔记" });
    expect(within(hotSection).getByText("热点生成界面")).toBeVisible();
    expect(within(hotSection).queryByText("记忆索引生成界面")).toBeNull();
    const memorySection = screen.getByRole("region", { name: "语义记忆索引" });
    expect(within(memorySection).getByText("记忆索引生成界面")).toBeVisible();
    expect(within(memorySection).queryByText("热点生成界面")).toBeNull();
  });

  it("degrades an invalid detail program to the fixed display without an error surface", async () => {
    const { emit, container } = await openWorkspace({
      getHotNote: vi.fn().mockResolvedValue(hotNote),
    });
    expect(await screen.findByText("固定热点目标")).toBeVisible();
    await act(async () => {
      emit("interface.generated", interfaceEventData("hot_note", "hot_note:s1", {
        interface_id: "iface-bad",
        tool_call_id: "call-bad",
        descriptor: {
          ...surfaceDescriptor("hot_note", "hot_note:s1", "非法热点界面"),
          program: 'root = UnknownWidget("非法组件")',
        },
      }), "39-0");
    });
    const hotSection = screen.getByRole("region", { name: "热点笔记" });
    await waitFor(() => expect(within(hotSection).getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible());
    expect(within(hotSection).getByText("固定热点目标")).toBeVisible();
    expect(within(hotSection).queryByText("非法热点界面")).toBeNull();
    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
    expect(container.querySelector("iframe")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("degrades a detail surface dataRef of the wrong kind and keeps the fixed display", async () => {
    const { emit, container } = await openWorkspace({
      getHotNote: vi.fn().mockResolvedValue(hotNote),
    });
    expect(await screen.findByText("固定热点目标")).toBeVisible();
    await act(async () => {
      emit("interface.generated", interfaceEventData("hot_note", "team_board:s1", {
        interface_id: "iface-wrong-kind",
        tool_call_id: "call-wrong-kind",
        descriptor: surfaceDescriptor("hot_note", "team_board:s1", "错绑定热点界面"),
      }), "40-0");
    });
    const hotSection = screen.getByRole("region", { name: "热点笔记" });
    await waitFor(() => expect(within(hotSection).getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible());
    expect(within(hotSection).getByText("固定热点目标")).toBeVisible();
    expect(within(hotSection).queryByText("错绑定热点界面")).toBeNull();
    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
  });

  it("keeps the fixed hot note display for old sessions without any interface event", async () => {
    await openWorkspace({ getHotNote: vi.fn().mockResolvedValue(hotNote) });
    expect(await screen.findByText("固定热点目标")).toBeVisible();
    expect(screen.getByText("固定热点")).toBeVisible();
    expect(screen.getByText("固定未决问题")).toBeVisible();
    expect(screen.getByText("固定手册")).toBeInTheDocument();
    expect(screen.queryByText(GENERATED_INTERFACE_FALLBACK_TEXT)).not.toBeInTheDocument();
  });

  it("keeps fixed detail displays for activity, team, review and validation when interfaces are downgraded", async () => {
    const { emit, container } = await openWorkspace({
      getTeamBoard: vi.fn().mockResolvedValue(board),
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    const timeline = await screen.findByRole("region", { name: "统一事件流" });
    const team = screen.getByRole("region", { name: "协作者团队" });
    expect(within(timeline).getByText("团队任务更新")).toBeVisible();
    expect(within(team).getByText("含硫添加剂更稳定")).toBeVisible();

    await act(async () => {
      emitReview(emit, {
        callId: "call-q",
        toolName: "search_compounds",
        server: "compound",
        input: { query: "碳酸乙烯酯" },
        output: {
          ok: true,
          summary: "固定查询摘要",
          items: [{ compound_id: "c1", name: "碳酸乙烯酯" }],
          validation: {
            status: "failed",
            scope: { covered: ["compound.exists"] },
            violations: [{ code: "v1", message: "查询结构异常" }],
          },
        },
        base: 41,
      });
      emit("interface.generated", interfaceEventData("activity_timeline", "activity_timeline:s1", {
        interface_id: "iface-activity-down",
        decision: "downgrade",
        reason: "活动时间线本轮降级为固定展示",
        descriptor: surfaceDescriptor("activity_timeline", "activity_timeline:s1", "不应出现的活动界面"),
      }), "41-3");
      emit("interface.generated", interfaceEventData("team_board", "team_board:s1", {
        interface_id: "iface-board-down",
        decision: "downgrade",
        reason: "团队看板本轮降级为固定展示",
        descriptor: surfaceDescriptor("team_board", "team_board:s1", "不应出现的看板界面"),
      }), "41-4");
      emit("interface.generated", interfaceEventData("review_detail", "review_record:s1", {
        interface_id: "iface-review-down",
        decision: "downgrade",
        reason: "审核明细本轮降级为固定展示",
        descriptor: surfaceDescriptor("review_detail", "review_record:s1", "不应出现的审核界面"),
      }), "41-5");
      emit("interface.generated", interfaceEventData("validation_detail", "validation_report:s1", {
        interface_id: "iface-validation-down",
        decision: "downgrade",
        reason: "核验明细本轮降级为固定展示",
        descriptor: surfaceDescriptor("validation_detail", "validation_report:s1", "不应出现的核验界面"),
      }), "41-6");
    });

    expect(await screen.findByText("活动时间线本轮降级为固定展示")).toBeVisible();
    expect(screen.getByText("团队看板本轮降级为固定展示")).toBeVisible();
    expect(screen.getByText("审核明细本轮降级为固定展示")).toBeVisible();
    expect(screen.getByText("核验明细本轮降级为固定展示")).toBeVisible();
    // Native detail displays return when generated detail is downgraded.
    expect(within(timeline).getByText("团队任务更新")).toBeVisible();
    expect(within(team).getByText("含硫添加剂更稳定")).toBeVisible();
    expect(screen.getByText("固定查询摘要")).toBeVisible();
    expect(screen.getAllByText(/查询结构异常/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/锂盐超量/).length).toBeGreaterThan(0);
    expect(screen.queryByText("不应出现的活动界面")).not.toBeInTheDocument();
    expect(screen.queryByText("不应出现的看板界面")).not.toBeInTheDocument();
    expect(screen.queryByText("不应出现的审核界面")).not.toBeInTheDocument();
    expect(screen.queryByText("不应出现的核验界面")).not.toBeInTheDocument();
    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
  });
});
