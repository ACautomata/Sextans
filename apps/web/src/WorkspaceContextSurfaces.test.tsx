import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

const user: User = {
  id: "u1", tenant_id: "t1", username: "lin", display_name: "林工", role: "member",
};

const task: Session = {
  id: "s1", tenant_id: "t1", user_id: user.id, kind: "research_task", stage: null,
  title: "当前任务", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null, run_state: "idle", active_run_id: null,
};

const DETAIL_SURFACES = [
  "hot_note",
  "memory_index",
  "activity_timeline",
  "team_board",
  "review_detail",
  "validation_detail",
] as const;

const SURFACE_REFS: Record<(typeof DETAIL_SURFACES)[number], string> = {
  hot_note: "hot_note:s1",
  memory_index: "memory_index:s1",
  activity_timeline: "activity_timeline:s1",
  team_board: "team_board:s1",
  review_detail: "review_record:s1",
  validation_detail: "validation_report:s1",
};

function freeViewProgram(refs: string | string[], title: string) {
  const html = '<div id="out"></div><script>var d=window.__SEXTANS_DATA__;document.getElementById("out").textContent=d.records.length;</script>';
  const dataRef = JSON.stringify(refs);
  return `root = Col([title, view])\ntitle = Title(${JSON.stringify(title)})\nview = HtmlView(${JSON.stringify(html)}, ${dataRef}, 240, "历史明细")`;
}

function legacySurfaceDescriptor(surface: string, refs: string | string[], title: string) {
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    surface,
    program: freeViewProgram(refs, title),
  };
}

function liveInterfaceEventData(
  surface: string,
  title: string,
  overrides: Record<string, unknown> = {},
) {
  return {
    tenant_id: "t1",
    interface_id: `iface-live-${surface}`,
    tool_call_id: `call-live-${surface}`,
    descriptor: {
      schema_version: "sextans.interface.v1",
      kind: "openui_lang",
      library: "@openuidev/intelligent-ui-library",
      library_version: "0.0.7",
      surface,
      program: `root = Col([title])\ntitle = Title(${JSON.stringify(title)})`,
      source_tool_call_ids: ["call-standalone-a", "call-standalone-b"],
    },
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
    sendMessage: vi.fn().mockResolvedValue({ message: {}, run_id: "run-never" }),
    decideArtifact: vi.fn().mockImplementation(
      (_sessionId: string, id: string) =>
        Promise.resolve({ ...artifact, id, status: "approved" }),
    ),
    resumeInterrupt: vi.fn().mockResolvedValue({}),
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
  { callId, toolName, server, input, output, base, decision = "allow" }: {
    callId: string;
    toolName: string;
    server: string;
    input: Record<string, unknown>;
    output?: Record<string, unknown>;
    base: number;
    decision?: "allow" | "deny" | "escalate";
  },
) {
  emit("review.decided", {
    tenant_id: "t1",
    tool_call_id: callId,
    tool_name: toolName,
    mcp_server: server,
    input,
    decision,
    reason: "常规查询，符合当前任务范围",
    rule: "classifier",
    review_mode: "auto",
  }, `${base}-0`);
  if (decision !== "allow") return;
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

function archivedSixSurfaceRecords() {
  const titles: Record<string, string> = {
    hot_note: "归档热点界面",
    memory_index: "归档记忆界面",
    activity_timeline: "归档时间线界面",
    team_board: "归档看板界面",
    review_detail: "归档审核界面",
    validation_detail: "归档核验界面",
  };
  return DETAIL_SURFACES.map((surface, index) =>
    archivedInterfaceRecord(
      `r-arch-${surface}`,
      index + 10,
      `iface-arch-${surface}`,
      legacySurfaceDescriptor(surface, SURFACE_REFS[surface], titles[surface]),
    ),
  );
}

function expectAllNativeRegionsVisible() {
  const hot = screen.getByRole("region", { name: "热点笔记" });
  expect(within(hot).getByText("固定热点目标")).toBeVisible();
  expect(within(hot).getByText("固定热点")).toBeVisible();
  expect(within(hot).getByText("版本 3")).toBeVisible();
  expect(within(hot).getByText("作者：u1")).toBeVisible();
  expect(within(hot).getByRole("link", { name: "原始事实 #1" })).toHaveAttribute(
    "href",
    "/api/sessions/s1/raw-records/raw-1",
  );

  const memory = screen.getByRole("region", { name: "语义记忆索引" });
  expect(within(memory).getByText("固定记忆摘要")).toBeVisible();
  expect(within(memory).getByText("固定记忆原因")).toBeVisible();
  expect(within(memory).getByRole("link", { name: "原始事实 #8" })).toHaveAttribute(
    "href",
    "/api/sessions/s1/raw-records/raw-1",
  );

  const timeline = screen.getByRole("region", { name: "统一事件流" });
  expect(within(timeline).getByText("团队任务更新")).toBeVisible();

  const team = screen.getByRole("region", { name: "协作者团队" });
  expect(within(team).getByText("核对成膜添加剂独立证据")).toBeVisible();
  expect(within(team).getByText("含硫添加剂更稳定")).toBeVisible();
  expect(within(team).getByText(/独立结论已写入共享任务/)).toBeVisible();
  expect(within(team).getByText("已完成")).toBeVisible();
  expect(within(team).getByLabelText("请求主助手调整任务")).toBeVisible();

  const stream = screen.getByRole("region", { name: "消息流" });
  expect(stream.querySelector('[data-query-record="call-q"]')).not.toBeNull();
  expect(within(stream).getByText("固定查询摘要")).toBeVisible();
  expect(within(stream).getAllByText("领域服务返回成功，领域核验未通过").length).toBeGreaterThan(0);
  expect(stream.querySelector(".query-validation-issues")).not.toBeNull();
  expect(stream.querySelector(".artifact-validation-issues")).not.toBeNull();
  expect(within(stream).getAllByText(/锂盐超量/).length).toBeGreaterThan(0);
  expect(within(stream).getByText("探索记录，不能确认为正式候选")).toBeVisible();
}

beforeEach(() => window.localStorage.clear());

describe("Workspace native context, collaboration and timeline regions (#177)", () => {
  it("keeps all six native regions when live non-message interface events arrive", async () => {
    const { emit, container } = await openWorkspace({
      getHotNote: vi.fn().mockResolvedValue(hotNote),
      listMemoryIndexes: vi.fn().mockResolvedValue([memoryIndex]),
      getTeamBoard: vi.fn().mockResolvedValue(board),
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    expect(await screen.findByText("固定热点目标")).toBeVisible();
    expect(screen.getByText("核对成膜添加剂独立证据")).toBeVisible();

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
        base: 50,
      });
      DETAIL_SURFACES.forEach((surface, index) => {
        emit("interface.generated", liveInterfaceEventData(surface, `新生成${surface}界面`), `51-${index}`);
      });
    });

    expect(screen.queryByText("此界面暂不可用，已降级为文字说明。")).toBeNull();
    for (const surface of DETAIL_SURFACES) {
      expect(screen.queryByText(`新生成${surface}界面`)).not.toBeInTheDocument();
    }
    expect(container.querySelectorAll("[data-generated-surface]")).toHaveLength(0);
    expect(container.querySelectorAll("[data-legacy-surface-replay]")).toHaveLength(0);
    expect(screen.getAllByText(/查询结构异常/).length).toBeGreaterThan(0);
    expectAllNativeRegionsVisible();
  });

  it("still renders message-surface controlled interfaces in the message stream", async () => {
    const { emit } = await openWorkspace();
    await act(async () => {
      emit("interface.generated", liveInterfaceEventData("message", "消息流受控界面"), "60-0");
    });
    const stream = screen.getByRole("region", { name: "消息流" });
    expect(await within(stream).findByText("消息流受控界面")).toBeVisible();
  });

  it("updates native projections on record changes without triggering regeneration or replacement", async () => {
    const { emit, api, openEventStream, container } = await openWorkspace({
      getHotNote: vi.fn().mockResolvedValue(hotNote),
      getTeamBoard: vi.fn().mockResolvedValue(board),
    });
    expect(await screen.findByText("固定热点目标")).toBeVisible();

    await act(async () => {
      emit("memory.hot_note.updated", {
        tenant_id: "t1",
        version: 4,
        note: {
          ...hotNote.note!,
          revision_id: "rev-4",
          version: 4,
          content: { ...hotNote.note!.content, goal: "更新后的原生热点目标" },
        },
      }, "61-0");
      emit("interface.generated", liveInterfaceEventData("hot_note", "不应替换热点界面"), "61-1");
    });

    const hot = screen.getByRole("region", { name: "热点笔记" });
    expect(await within(hot).findByText("更新后的原生热点目标")).toBeVisible();
    expect(within(hot).getByText("版本 4")).toBeVisible();
    expect(within(hot).queryByText("不应替换热点界面")).not.toBeInTheDocument();
    expect(container.querySelectorAll("[data-generated-surface]")).toHaveLength(0);
    expect(api.sendMessage).not.toHaveBeenCalled();
    expect(openEventStream).toHaveBeenCalledTimes(1);
  });

  it("replays legacy archived surface records read-only without replacing any native region", async () => {
    const records = [
      ...archivedSixSurfaceRecords(),
      archiveRecord({
        id: "r-arch-review",
        sequence: 1,
        kind: "review.decided",
        correlation_id: "call-q",
        payload: {
          tool_call_id: "call-q",
          tool_name: "search_compounds",
          mcp_server: "compound",
          input: { query: "碳酸乙烯酯" },
          decision: "allow",
          reason: "常规查询，符合当前任务范围",
          rule: "classifier",
          review_mode: "auto",
        },
      }),
      archiveRecord({
        id: "r-arch-tool",
        sequence: 2,
        correlation_id: "call-q",
        payload: {
          tool_call_id: "call-q",
          tool_name: "search_compounds",
          status: "success",
          duration_ms: 9,
          output: {
            ok: true,
            summary: "固定查询摘要",
            validation: {
              status: "failed",
              scope: { covered: ["compound.exists"] },
              violations: [{ code: "v1", message: "查询结构异常" }],
            },
          },
        },
      }),
    ];
    const { container, emit } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue({ status: ARCHIVE_STATUS, records }),
      getHotNote: vi.fn().mockResolvedValue(hotNote),
      listMemoryIndexes: vi.fn().mockResolvedValue([memoryIndex]),
      getTeamBoard: vi.fn().mockResolvedValue(board),
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    await act(async () => {
      emitReview(emit, {
        callId: "call-q",
        toolName: "search_compounds",
        server: "compound",
        input: { query: "碳酸乙烯酯" },
        output: {
          ok: true,
          summary: "固定查询摘要",
          validation: {
            status: "failed",
            scope: { covered: ["compound.exists"] },
            violations: [{ code: "v1", message: "查询结构异常" }],
          },
        },
        base: 80,
      });
    });

    for (const title of [
      "归档热点界面",
      "归档记忆界面",
      "归档时间线界面",
      "归档看板界面",
      "归档审核界面",
      "归档核验界面",
    ]) {
      expect(await screen.findByText(title)).toBeVisible();
    }
    expect(container.querySelectorAll("[data-legacy-surface-replay]")).toHaveLength(6);
    for (const surface of DETAIL_SURFACES) {
      const block = container.querySelector(`[data-legacy-surface-replay="${surface}"]`);
      expect(block).not.toBeNull();
      expect(block).toHaveTextContent("历史生成明细（只读回放）");
      for (const frame of block?.querySelectorAll("iframe") ?? []) {
        expect(frame.getAttribute("sandbox")).toBe("allow-scripts");
      }
    }
    expect(container.querySelectorAll("[data-generated-surface]")).toHaveLength(0);
    // Native detail bodies are never hidden by replayed archived surfaces.
    expect(screen.getAllByText(/查询结构异常/).length).toBeGreaterThan(0);
    expectAllNativeRegionsVisible();
  });

  it("does not replay cross-task archived surface records", async () => {
    const records = [
      archivedInterfaceRecord(
        "r-cross",
        1,
        "iface-cross",
        legacySurfaceDescriptor("hot_note", "hot_note:other-task", "跨任务归档热点界面"),
      ),
    ];
    const { container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue({ status: ARCHIVE_STATUS, records }),
      getHotNote: vi.fn().mockResolvedValue(hotNote),
    });
    expect(await screen.findByText("固定热点目标")).toBeVisible();
    expect(screen.queryByText("跨任务归档热点界面")).not.toBeInTheDocument();
    expect(container.querySelector('[data-legacy-surface-replay="hot_note"]')).toBeNull();
  });

  it("keeps review conclusions, deterministic validation, human confirmation and artifact controls native", async () => {
    const passedArtifact: Artifact = {
      ...artifact,
      id: "art-ok",
      title: "可确认候选分子",
      validation_state: "verified",
      validation_report: { status: "passed", scope: { covered: ["valence"] } },
    };
    const decideArtifact = vi.fn().mockImplementation(
      (_sessionId: string, id: string) =>
        Promise.resolve({ ...passedArtifact, id, status: "approved" }),
    );
    const { emit, container, api } = await openWorkspace({
      getHotNote: vi.fn().mockResolvedValue(hotNote),
      getTeamBoard: vi.fn().mockResolvedValue(board),
      listArtifacts: vi.fn().mockResolvedValue([artifact, passedArtifact]),
      decideArtifact,
    });
    expect(await screen.findByText("探索记录，不能确认为正式候选")).toBeVisible();

    await act(async () => {
      emitReview(emit, {
        callId: "call-q",
        toolName: "search_compounds",
        server: "compound",
        input: { query: "碳酸乙烯酯" },
        output: {
          ok: true,
          summary: "固定查询摘要",
          validation: {
            status: "failed",
            scope: { covered: ["compound.exists"] },
            violations: [{ code: "v1", message: "查询结构异常" }],
          },
        },
        base: 70,
      });
      emitReview(emit, {
        callId: "call-escalate",
        toolName: "compute_properties",
        server: "properties",
        input: { smiles: ["CCO"] },
        base: 71,
        decision: "escalate",
      });
      emitReview(emit, {
        callId: "call-deny",
        toolName: "run_experiment",
        server: "formulation",
        input: {},
        base: 72,
        decision: "deny",
      });
      emit("interrupt.requested", {
        tenant_id: "t1",
        run_id: "run-gate",
        interrupt_id: "gate-1",
        reviews: [
          {
            tool_call_id: "call-escalate",
            tool_name: "compute_properties",
            mcp_server: "properties",
            input: { smiles: ["CCO"] },
            reason: "批量计算需您确认",
          },
        ],
      }, "73-0");
      emit("interface.generated", liveInterfaceEventData("review_detail", "审核明细改写尝试"), "73-1");
      emit("interface.generated", liveInterfaceEventData("validation_detail", "核验明细改写尝试"), "73-2");
      emit("interface.generated", liveInterfaceEventData("message", "消息流说明界面"), "73-3");
    });

    expect(await screen.findByText("消息流说明界面")).toBeVisible();
    expect(screen.queryByText("审核明细改写尝试")).not.toBeInTheDocument();
    expect(screen.queryByText("核验明细改写尝试")).not.toBeInTheDocument();
    expect(container.querySelectorAll("[data-generated-surface]")).toHaveLength(0);

    // Review conclusions stay native and complete.
    expect(screen.getAllByText("已放行").length).toBeGreaterThan(0);
    expect(screen.getAllByText("需您确认").length).toBeGreaterThan(0);
    expect(screen.getByText("已拒绝")).toBeVisible();

    // Human confirmation card controls remain native and operational.
    expect(screen.getByText("需要您确认")).toBeVisible();
    const confirmButton = screen.getByRole("button", { name: "确认执行" });
    expect(confirmButton).toBeEnabled();
    expect(screen.getByRole("button", { name: "编辑参数" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "拒绝执行" })).toBeEnabled();
    fireEvent.click(confirmButton);
    await waitFor(() => expect(api.resumeInterrupt).toHaveBeenCalled());

    // Artifact edit/confirm/reject controls stay native and operational.
    expect(screen.getByRole("button", { name: "编辑产物" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "拒绝产物" })).toBeEnabled();
    const approveButton = screen.getByRole("button", { name: "确认产物" });
    expect(approveButton).toBeEnabled();
    fireEvent.click(approveButton);
    await waitFor(() =>
      expect(decideArtifact).toHaveBeenCalledWith("s1", "art-ok", "confirm", undefined),
    );

    // Deterministic validation details are never hidden by generated interfaces.
    expect(screen.getAllByText(/查询结构异常/).length).toBeGreaterThan(0);
    expect(container.querySelector(".query-validation-issues")).not.toBeNull();
    expect(container.querySelector(".artifact-validation-issues")).not.toBeNull();
    expect(screen.getAllByText(/锂盐超量/).length).toBeGreaterThan(0);
    expect(screen.getByText("探索记录，不能确认为正式候选")).toBeVisible();
  });
});
