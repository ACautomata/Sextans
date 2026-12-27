import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError } from "@sextans/api-client";
import type {
  ApiClient,
  Message,
  RawArchiveAnomaly,
  RawArchiveRecord,
  RawArchiveStatus,
  Session,
  SSEEvent,
  TeamBoard,
  Teammate,
  User,
} from "@sextans/api-client";
import { Workspace } from "./components/Workspace";

const member: User = {
  id: "u1", tenant_id: "t1", username: "lin", display_name: "林工", role: "member",
};
const viewer: User = { ...member, id: "v1", username: "view", display_name: "访客", role: "viewer" };
const admin: User = { ...member, id: "a1", username: "admin", display_name: "管理账号", role: "admin" };

const task: Session = {
  id: "s1", tenant_id: "t1", user_id: "u1", kind: "research_task", stage: null,
  title: "低阻抗电解液研发", status: "active", depth: 0, parent_session_id: null,
  read_only: false, run_state: "idle", created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z", last_message_at: null,
};

const teammate: Teammate = {
  id: "tm1", research_task_id: "s1", actor_id: "teammate:tm1", name: "调查员甲",
  task: "调查成膜添加剂", tools: [], context_refs: [], raw_record_refs: [],
  status: "executing", result: null, error: null, run_id: "run-mate",
  created_at: task.created_at, updated_at: task.created_at,
};

const board: TeamBoard = {
  tasks: [{
    id: "board1", research_task_id: "s1", parent_task_id: null, title: "调查添加剂",
    detail: "对比三种添加剂", creator_actor_id: "main", assignee_actor_id: "teammate:tm1",
    status: "ready", dependencies: [], result: null, blocked_reason: null, error: null,
    record_refs: [], version: 3, created_at: task.created_at, updated_at: task.created_at,
  }],
  messages: [],
};

function fakeSource(): EventSource {
  return { close: vi.fn(), onerror: null } as unknown as EventSource;
}

function sseEvent(type: SSEEvent["type"], data: Record<string, unknown>, id = "1-0", cursor?: string): SSEEvent {
  return {
    schema_version: "1", id, type, session_id: "s1", data,
    created_at: "2026-01-01T00:00:00Z", ...(cursor ? { cursor } : {}),
  };
}

function fakeApi(overrides: Partial<ApiClient> = {}): ApiClient {
  return {
    listSessions: vi.fn().mockResolvedValue([task]),
    getSession: vi.fn().mockResolvedValue(task),
    listMessages: vi.fn().mockResolvedValue([]),
    listArtifacts: vi.fn().mockResolvedValue([]),
    listTeammates: vi.fn().mockResolvedValue([teammate]),
    getTeamBoard: vi.fn().mockResolvedValue(board),
    listPendingConfirmations: vi.fn().mockResolvedValue([]),
    createSession: vi.fn().mockResolvedValue({ ...task, id: "task-2" }),
    sendMessage: vi.fn().mockResolvedValue({
      message: { id: "m-new", session_id: "s1", seq: 1, role: "user", content: [{ type: "text", text: "你好" }], artifact_refs: [], skill_activations: [], created_at: task.created_at },
      run_id: "r1",
    }),
    stopRun: vi.fn().mockResolvedValue({ cancelled: true }),
    cancelTeammate: vi.fn().mockResolvedValue({ ...teammate, status: "cancelled" }),
    requestTeamAdjustment: vi.fn().mockResolvedValue(undefined),
    resumeInterrupt: vi.fn().mockResolvedValue({ run_id: "r2" }),
    openEventStream: vi.fn().mockReturnValue(fakeSource()),
    logout: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  } as unknown as ApiClient;
}

describe("Workspace permissions", () => {
  it("makes viewers read-only across UI actions while still allowing navigation", async () => {
    const api = fakeApi();
    render(<Workspace api={api} user={viewer} onLogout={vi.fn()} />);
    const input = await screen.findByPlaceholderText("查看者只读，可浏览任务、证据与团队动态");
    expect(input).toBeDisabled();
    expect(screen.queryByRole("button", { name: "新建研发任务" })).not.toBeInTheDocument();
    expect(screen.getByText("查看者", { selector: ".role-badge" })).toBeInTheDocument();
    expect(screen.getByText("只读")).toBeInTheDocument();
    const team = screen.getByRole("region", { name: "协作者团队" });
    expect(within(team).queryByRole("button", { name: "取消协作者" })).not.toBeInTheDocument();
    expect(within(team).queryByLabelText("请求主助手调整任务")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "发送" })).toBeDisabled();
  });

  it("lets administrators browse but not write another member's task", async () => {
    const api = fakeApi();
    render(<Workspace api={api} user={admin} onLogout={vi.fn()} />);
    const input = await screen.findByPlaceholderText("仅任务所有者可操作，管理员只读查看");
    expect(input).toBeDisabled();
    expect(screen.getByText("管理员", { selector: ".role-badge" })).toBeInTheDocument();
    expect(screen.getByText("只读")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "新建研发任务" })).toBeInTheDocument();
  });
});

describe("Workspace confirmation recovery", () => {
  const interrupted: Session = { ...task, run_state: "interrupted", last_event_id: "9-0" };
  const confirmation = {
    confirmation_id: "conf-1",
    interrupt_id: "gate-restored",
    run_id: "run-1",
    actor_kind: "teammate" as const,
    actor_id: "teammate:tm1",
    version: 2,
    reviews: [{
      tool_call_id: "call-1", tool_name: "search_compounds", mcp_server: "compound",
      input: { query: "成膜添加剂" }, reason: "批量检索需您确认",
    }],
  };

  it("restores the durable confirmation gate with its current version after stream loss", async () => {
    const resumeInterrupt = vi.fn().mockResolvedValue({ run_id: "r2" });
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue(interrupted),
      listPendingConfirmations: vi.fn().mockResolvedValue([confirmation]),
      resumeInterrupt,
    });
    render(<Workspace api={api} user={member} onLogout={vi.fn()} />);
    expect(await screen.findByPlaceholderText("等待您确认后继续…")).toBeDisabled();
    expect(await screen.findByText("需要您确认")).toBeInTheDocument();
    expect(screen.getByText("来自协作者 teammate:tm1")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认执行" }));
    await waitFor(() =>
      expect(resumeInterrupt).toHaveBeenCalledWith(
        "s1",
        "gate-restored",
        expect.objectContaining({ action: "confirm", expectedVersion: 2 }),
        expect.any(String),
      ),
    );
  });

  it("lets the owner reload missing confirmations without unlocking an interrupted task", async () => {
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue(interrupted),
      listPendingConfirmations: vi.fn().mockResolvedValueOnce([]).mockResolvedValue([{
        ...confirmation, actor_kind: "main_assistant", actor_id: "main",
      }]),
    });
    render(<Workspace api={api} user={member} onLogout={vi.fn()} />);
    const retry = await screen.findByRole("button", { name: "重新同步确认事项" });
    expect(screen.getByLabelText("研发目标")).toBeDisabled();
    fireEvent.click(retry);
    expect(await screen.findByRole("button", { name: "确认执行" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "重新同步确认事项" })).not.toBeInTheDocument();
    expect(screen.getByLabelText("研发目标")).toBeDisabled();
  });
});

describe("Workspace cancellation and disconnect recovery", () => {
  it("keeps the active run when a stop request has not been acknowledged yet", async () => {
    const running: Session = { ...task, run_state: "running", active_run_id: "starting" };
    const getSession = vi.fn().mockResolvedValue(running);
    const api = fakeApi({ getSession, stopRun: vi.fn().mockResolvedValue({ cancelled: false }) });
    render(<Workspace api={api} user={member} onLogout={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "停止" }));
    expect(await screen.findByRole("button", { name: "停止" })).toBeEnabled();
    expect(screen.queryByText("已取消等待")).not.toBeInTheDocument();
  });

  it("cancels a waiting run when the runtime has no in-flight task and unlocks input", async () => {
    const waiting: Session = {
      ...task, run_state: "waiting", waiting_for: [{ operation_id: "op-wait" }],
    };
    const stopRun = vi.fn().mockResolvedValue({ cancelled: false });
    const getSession = vi.fn().mockResolvedValueOnce(waiting)
      .mockResolvedValue({ ...task, run_state: "cancelled" });
    const api = fakeApi({ getSession, stopRun });
    render(<Workspace api={api} user={member} onLogout={vi.fn()} />);
    expect(await screen.findByText("等待异步操作完成，可继续输入。")).toBeVisible();
    expect(screen.getByText(/等待操作：#op-wait/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "取消等待" }));
    await waitFor(() => expect(stopRun).toHaveBeenCalledWith("s1"));
    await waitFor(() =>
      expect(screen.getByPlaceholderText("描述你的研发目标…")).toBeEnabled(),
    );
    expect(await screen.findByText("已取消等待")).toBeInTheDocument();
    expect(screen.queryByText("等待异步操作完成，可继续输入。")).not.toBeInTheDocument();
  });

  it("refreshes persisted messages and pending gates when the stream errors", async () => {
    const captures: { source: (EventSource & { onerror: ((event: Event) => void) | null }) | null } = { source: null };
    const running: Session = { ...task, run_state: "running", active_run_id: "r1", last_event_id: "10-0" };
    const idle: Session = { ...running, run_state: "idle", active_run_id: null };
    const initial: Message[] = [{
      id: "m1", session_id: "s1", seq: 1, role: "user",
      content: [{ type: "text", text: "早期问题" }], artifact_refs: [], skill_activations: [],
      created_at: "2026-01-01T00:00:00Z",
    }];
    const recovered: Message[] = [
      ...initial,
      {
        id: "m2", session_id: "s1", seq: 2, role: "assistant",
        content: [{ type: "text", text: "断线期间完成的回复" }], artifact_refs: [], skill_activations: [],
        created_at: "2026-01-01T00:00:01Z",
      },
    ];
    const getSession = vi.fn()
      .mockResolvedValueOnce(running)
      .mockResolvedValueOnce(idle);
    const listMessages = vi.fn()
      .mockResolvedValueOnce(initial)
      .mockResolvedValueOnce(recovered);
    const listPendingConfirmations = vi.fn().mockResolvedValue([]);
    const api = fakeApi({
      getSession,
      listMessages,
      listPendingConfirmations,
      openEventStream: vi.fn().mockImplementation(() => {
        captures.source = fakeSource() as EventSource & { onerror: ((event: Event) => void) | null };
        return captures.source;
      }),
    });
    render(<Workspace api={api} user={member} onLogout={vi.fn()} />);
    expect(await screen.findByText("早期问题")).toBeInTheDocument();
    act(() => {
      captures.source?.onerror?.(new Event("error"));
    });
    expect(await screen.findByText("断线期间完成的回复")).toBeInTheDocument();
    await waitFor(() => expect(getSession).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(listPendingConfirmations).toHaveBeenCalledTimes(2));
    expect(screen.getByPlaceholderText("描述你的研发目标…")).toBeEnabled();
  });
});

describe("Workspace collaborative stream", () => {
  it("renders teammates in the unified stream without masquerading as the user or main assistant", async () => {
    let emit: ((event: SSEEvent) => void) | null = null;
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue({ ...task, run_state: "running", last_event_id: "10-0" }),
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
    });
    render(<Workspace api={api} user={member} onLogout={vi.fn()} />);
    const center = await screen.findByRole("main");
    expect(await screen.findByPlaceholderText("助手正在处理…")).toBeInTheDocument();
    act(() => {
      emit?.(sseEvent("session.status", {
        tenant_id: "t1", run_id: "run-mate", status: "running",
        actor_kind: "teammate", actor_id: "teammate:tm1",
      }, "evt-1", "11-0"));
      emit?.(sseEvent("message.delta", { run_id: "run-mate", delta: "独立检索中" }, "evt-2", "12-0"));
    });
    expect(await within(center).findByText("独立检索中")).toBeInTheDocument();
    expect(within(center).getByText(/协作者 teammate:tm1 正在回复/)).toBeInTheDocument();
    expect(within(center).queryByText("用户指令")).not.toBeInTheDocument();
    expect(center.querySelector(".msg-assistant")).toBeNull();

    act(() => {
      emit?.(sseEvent("message.completed", {
        run_id: "run-mate", actor_kind: "teammate", actor_id: "teammate:tm1",
        content: [{ type: "text", text: "协作者独立结论" }], status: "completed",
      }, "evt-3", "13-0"));
    });
    expect(await within(center).getByText("协作者回复")).toBeInTheDocument();
    expect(within(center).getAllByText(/协作者独立结论/).length).toBeGreaterThan(0);
    expect(within(center).queryByText("用户指令")).not.toBeInTheDocument();
    expect(center.querySelector(".msg-assistant")).toBeNull();
    expect(screen.getByPlaceholderText("助手正在处理…")).toBeInTheDocument();
  });

  it("shows the retry time for a throttled cancellation only in the team panel", async () => {
    const api = fakeApi({
      cancelTeammate: vi.fn().mockRejectedValue(new ApiError(429, "RATE_LIMITED", "too many requests", 8)),
    });
    render(<Workspace api={api} user={member} onLogout={vi.fn()} />);
    const team = await screen.findByRole("region", { name: "协作者团队" });
    fireEvent.click(await within(team).findByRole("button", { name: "取消协作者" }));
    expect(await within(team).findByRole("alert")).toHaveTextContent("请 8 秒后重试");
    expect(screen.getAllByRole("alert")).toHaveLength(1);
  });

  it("forwards team task versions and keeps cancellation failures visible", async () => {
    const requestTeamAdjustment = vi.fn().mockResolvedValue(undefined);
    const cancelTeammate = vi
      .fn()
      .mockRejectedValue(new ApiError(409, "CONFLICT", "finished"));
    const api = fakeApi({ requestTeamAdjustment, cancelTeammate });
    render(<Workspace api={api} user={member} onLogout={vi.fn()} />);
    const team = await screen.findByRole("region", { name: "协作者团队" });
    await within(team).findByText("调查员甲");
    fireEvent.click(within(team).getByRole("button", { name: "取消协作者" }));
    expect(await within(team).findByText(/取消协作者失败/)).toBeInTheDocument();

    fireEvent.change(within(team).getByLabelText("调整目标"), { target: { value: "board1" } });
    fireEvent.change(within(team).getByLabelText("请求主助手调整任务"), { target: { value: "请调整任务顺序" } });
    fireEvent.click(within(team).getByRole("button", { name: "请求调整" }));
    await waitFor(() =>
      expect(requestTeamAdjustment).toHaveBeenCalledWith("s1", "请调整任务顺序", "board1", 3),
    );
  });

  it("loads archive diagnostics, anomalies and raw facts into the right panel", async () => {
    const status: RawArchiveStatus = {
      record_count: 1, archive: "incomplete", prompt_trimmed: true, raw_missing: true,
      last_sequence: 2, anomaly_count: 1, pending_count: 1, limited_count: 0,
      object_incomplete: true, historical_limited: false,
    };
    const anomalies: RawArchiveAnomaly[] = [{
      kind: "missing_object", object_key: "raw/missing.json", record_id: "r2", detail: "对象不存在",
    }];
    const records: RawArchiveRecord[] = [{
      id: "r1", tenant_id: "t1", session_id: "s1", user_id: "u1", run_id: "run-1", sequence: 1,
      actor_kind: "main_assistant", actor_id: "main", role: "member", kind: "domain.validation.completed",
      payload: { ok: true }, payload_text: '{"ok":true}', sha256: "a".repeat(64), source: "raw_runtime",
      integrity: "complete", integrity_verified: true, history_completeness: "complete",
      correlation_id: null, causation_id: null, references: [], created_at: task.created_at,
    }];
    const api = fakeApi({
      getRawArchiveStatus: vi.fn().mockResolvedValue(status),
      listRawArchiveAnomalies: vi.fn().mockResolvedValue(anomalies),
      listRawArchiveRecords: vi.fn().mockResolvedValue(records),
    });
    render(<Workspace api={api} user={member} onLogout={vi.fn()} />);
    const context = await screen.findByRole("complementary", { name: "上下文面板" });
    expect(await within(context).findByText("待完成对象 1 项")).toBeInTheDocument();
    expect(within(context).getByText("缺失记录")).toBeInTheDocument();
    expect(within(context).getByText("raw/missing.json")).toBeInTheDocument();
    expect(within(context).getByText(/原始事实记录（1 条）/)).toBeInTheDocument();
    expect(within(context).getByText(/domain\.validation\.completed/)).toBeInTheDocument();
  });
});

describe("Workspace active session restoration", () => {
  it("restores the last selected task after reload instead of falling back to a legacy session", async () => {
    const store = new Map<string, string>();
    Object.defineProperty(window, "localStorage", {
      configurable: true,
      value: {
        clear: () => store.clear(),
        getItem: (key: string) => store.get(key) ?? null,
        setItem: (key: string, value: string) => store.set(key, String(value)),
      },
    });
    const legacy: Session = {
      ...task, id: "legacy-1", user_id: "u1", kind: "legacy_stage", stage: "molecule",
      title: "历史阶段会话：分子筛查（只读示例）", read_only: true,
    };
    const firstApi = fakeApi();
    const first = render(<Workspace api={firstApi} user={member} onLogout={vi.fn()} />);
    const lineage = await screen.findByRole("complementary", { name: "会话脉络" });
    fireEvent.click(within(lineage).getByRole("button", { name: /低阻抗电解液研发/ }));
    await waitFor(() => expect(firstApi.getSession).toHaveBeenLastCalledWith("s1"));
    first.unmount();

    const secondApi = fakeApi({
      listSessions: vi.fn().mockResolvedValue([legacy, task]),
      getSession: vi.fn().mockImplementation(async (id: string) =>
        id === legacy.id ? legacy : task),
    });
    render(<Workspace api={secondApi} user={member} onLogout={vi.fn()} />);
    const restoredLineage = await screen.findByRole("complementary", { name: "会话脉络" });
    expect(await screen.findByRole("heading", { name: "低阻抗电解液研发" })).toBeVisible();
    expect(within(restoredLineage).getByRole("button", { name: /低阻抗电解液研发/ }))
      .toHaveAttribute("aria-current", "true");
    expect(secondApi.getSession).toHaveBeenCalledWith("s1");
    store.clear();
  });
});

describe("Workspace review mode updates", () => {
  it("keeps a review mode change when the initial session load resolves later", async () => {
    let resolveSession: ((value: Session) => void) | undefined;
    const delayedSession = new Promise<Session>((resolve) => {
      resolveSession = resolve;
    });
    const setReviewMode = vi.fn().mockResolvedValue({ ...task, review_mode: "manual" });
    const api = fakeApi({
      getSession: vi.fn().mockReturnValue(delayedSession),
      setReviewMode,
    });
    render(<Workspace api={api} user={member} onLogout={vi.fn()} />);
    const toggle = await screen.findByRole("button", { name: "切换为手动审核" });
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(setReviewMode).toHaveBeenCalledWith("s1", "manual"),
    );
    await screen.findByRole("button", { name: "切换为自动审核" });
    await act(async () => {
      resolveSession?.(task);
    });
    expect(screen.getByRole("button", { name: "切换为自动审核" })).toBeVisible();
  });
});

describe("Workspace browser network status", () => {
  it("shows a connection interruption notice when the browser goes offline", async () => {
    const api = fakeApi();
    render(<Workspace api={api} user={member} onLogout={vi.fn()} />);
    expect(await screen.findByPlaceholderText("描述你的研发目标…")).toBeVisible();
    act(() => {
      window.dispatchEvent(new Event("offline"));
    });
    expect(await screen.findByText(/连接已中断/)).toBeInTheDocument();
  });
});
