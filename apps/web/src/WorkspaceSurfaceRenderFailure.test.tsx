import { act, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ApiClient,
  HotNote,
  Session,
  SSEEvent,
  TeamBoard,
  User,
} from "@sextans/api-client";

const { rendererMock } = vi.hoisted(() => ({
  rendererMock: vi.fn(() => {
    throw new Error("renderer exploded");
  }),
}));

vi.mock("@openuidev/react-lang", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@openuidev/react-lang")>();
  return { ...actual, Renderer: rendererMock };
});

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
  return { ...view, emit };
}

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

beforeEach(() => {
  rendererMock.mockClear();
  window.localStorage.clear();
  vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("Workspace context and collaboration surface render failures", () => {
  it("restores the native hot note detail when the surface renderer throws", async () => {
    const { emit, container } = await openWorkspace({
      getHotNote: vi.fn().mockResolvedValue(hotNote),
    });
    expect(await screen.findByText("固定热点目标")).toBeVisible();

    await act(async () => {
      emit("interface.generated", interfaceEventData("hot_note", "hot_note:s1"), "40-0");
    });

    await waitFor(() => expect(rendererMock).toHaveBeenCalled());
    expect(screen.getByText("固定热点目标")).toBeVisible();
    expect(screen.getByText("固定热点")).toBeVisible();
    expect(screen.queryByText(GENERATED_INTERFACE_FALLBACK_TEXT)).not.toBeInTheDocument();
    expect(container.querySelector('[data-generated-surface="hot_note"]')).toBeNull();
  });

  it("restores the native team board detail when the surface renderer throws", async () => {
    const { emit, container } = await openWorkspace({
      getTeamBoard: vi.fn().mockResolvedValue(board),
    });
    const team = await screen.findByRole("region", { name: "协作者团队" });
    expect(within(team).getByText("核对成膜添加剂独立证据")).toBeVisible();

    await act(async () => {
      emit("interface.generated", interfaceEventData("team_board", "team_board:s1"), "41-0");
    });

    await waitFor(() => expect(rendererMock).toHaveBeenCalled());
    expect(within(team).getByText("核对成膜添加剂独立证据")).toBeVisible();
    expect(within(team).getByText("含硫添加剂更稳定")).toBeVisible();
    expect(within(team).getByText(/独立结论已写入共享任务/)).toBeVisible();
    expect(screen.queryByText(GENERATED_INTERFACE_FALLBACK_TEXT)).not.toBeInTheDocument();
    expect(container.querySelector('[data-generated-surface="team_board"]')).toBeNull();
  });

  it("restores the native query detail when the review detail renderer throws", async () => {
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
        },
        base: 42,
      });
    });
    expect(await screen.findByText("固定查询摘要")).toBeVisible();
    expect(container.querySelector('[data-query-record="call-q"]')).not.toBeNull();

    await act(async () => {
      emit("interface.generated", interfaceEventData("review_detail", "review_record:s1"), "42-3");
    });

    await waitFor(() => expect(rendererMock).toHaveBeenCalled());
    expect(screen.getByText("固定查询摘要")).toBeVisible();
    expect(container.querySelector('[data-query-record="call-q"]')).not.toBeNull();
    expect(screen.queryByText(GENERATED_INTERFACE_FALLBACK_TEXT)).not.toBeInTheDocument();
    expect(container.querySelector('[data-generated-surface="review_detail"]')).toBeNull();
  });
});
