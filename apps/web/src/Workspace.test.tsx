import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient, type Message, type SSEEvent, type Session, type User } from "@sextans/api-client";
import { Workspace } from "./components/Workspace";

beforeEach(() => {
  window.localStorage.clear();
});

const user: User = {
  id: "u1",
  tenant_id: "t1",
  username: "lin",
  display_name: "林工",
  role: "member",
};

const rootSession: Session = {
  id: "s1",
  tenant_id: "t1",
  user_id: "u1",
  kind: "research_task",
  stage: null,
  title: "高镍三元电解液添加剂筛查",
  status: "active",
  depth: 0,
  parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null,
};

const childSession: Session = {
  ...rootSession,
  id: "s2",
  stage: "formulation",
  title: "NCM811 电解液配方筛查（PS 路线）",
  depth: 1,
  parent_session_id: "s1",
};

const messages: Message[] = [
  {
    id: "m1",
    session_id: "s1",
    seq: 1,
    role: "user",
    content: [{ type: "text", text: "找适合高镍三元电解液的成膜添加剂" }],
    artifact_refs: [],
    skill_activations: [],
    created_at: "2026-01-01T00:00:00Z",
  },
  {
    id: "m2",
    session_id: "s1",
    seq: 2,
    role: "assistant",
    content: [{ type: "text", text: "我先检索文献与专利。" }],
    artifact_refs: ["art-1"],
    skill_activations: ["molecule-screening", "literature-evidence"],
    created_at: "2026-01-01T00:00:01Z",
  },
];

function fakeSource(): EventSource {
  return { close: vi.fn(), onerror: null } as unknown as EventSource;
}

function sseEvent(type: SSEEvent["type"], data: Record<string, unknown>, id = "1-0"): SSEEvent {
  return {
    schema_version: "1",
    id,
    type,
    session_id: "s1",
    data,
    created_at: "2026-01-01T00:00:00Z",
  };
}

function fakeApi(overrides: Partial<ApiClient> = {}): ApiClient {
  return {
    listSessions: vi.fn().mockResolvedValue([rootSession, childSession]),
    getSession: vi.fn().mockImplementation((id: string) =>
      Promise.resolve(id === "s2" ? childSession : rootSession),
    ),
    listMessages: vi.fn().mockResolvedValue(messages),
    createSession: vi.fn().mockResolvedValue(childSession),
    sendMessage: vi.fn().mockResolvedValue({
      message: { ...messages[0], id: "m3", seq: 3, content: [{ type: "text", text: "筛选含硫添加剂" }] },
      run_id: "r1",
    }),
    stopRun: vi.fn().mockResolvedValue({ cancelled: true }),
    openEventStream: vi.fn().mockReturnValue(fakeSource()),
    logout: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  } as unknown as ApiClient;
}

describe("Workspace workbench", () => {
  it("renders the three-column workbench with top bar, lineage, stream, composer and context panel", async () => {
    const api = fakeApi();
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);

    const lineage = await screen.findByRole("complementary", { name: "会话脉络" });
    const context = screen.getByRole("complementary", { name: "上下文面板" });
    const center = screen.getByRole("main");

    // Top bar
    expect(screen.getByText("LISHEN")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "高镍三元电解液添加剂筛查" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /交接/ })).not.toBeInTheDocument();
    expect(screen.getByText("林工")).toBeInTheDocument();

    // Lineage tree
    expect(within(lineage).getByText("会话脉络")).toBeInTheDocument();
    expect(within(lineage).getByText("NCM811 电解液配方筛查（PS 路线）")).toBeInTheDocument();
    expect(within(lineage).getByText("下游会话")).toBeInTheDocument();

    // Message stream
    expect(within(center).getByText("找适合高镍三元电解液的成膜添加剂")).toBeInTheDocument();
    expect(within(center).getByText("我先检索文献与专利。")).toBeInTheDocument();

    // Context panel populated from available data
    expect(within(context).getByText("分子筛查")).toBeInTheDocument();
    expect(within(context).getByText("文献检索")).toBeInTheDocument();
    expect(within(context).getByText("产物 1")).toBeInTheDocument();
    expect(
      within(context).getByText("下游会话「NCM811 电解液配方筛查（PS 路线）」"),
    ).toBeInTheDocument();

    // Composer
    expect(within(center).getByPlaceholderText("描述你的研发目标…")).toBeInTheDocument();
    expect(within(center).getByRole("button", { name: "发送" })).toBeInTheDocument();
  });

  it("sends a message through the composer", async () => {
    const api = fakeApi();
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const input = await screen.findByPlaceholderText("描述你的研发目标…");
    fireEvent.change(input, { target: { value: "筛选含硫添加剂" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() =>
      expect(api.sendMessage).toHaveBeenCalledWith("s1", "筛选含硫添加剂", expect.any(String)),
    );
  });

  it("switches sessions from the lineage tree", async () => {
    const api = fakeApi();
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const lineage = await screen.findByRole("complementary", { name: "会话脉络" });
    fireEvent.click(
      within(lineage).getByRole("button", { name: /NCM811 电解液配方筛查（PS 路线）/ }),
    );
    await waitFor(() => expect(api.listMessages).toHaveBeenCalledWith("s2"));
    await waitFor(() =>
      expect(
        screen.getByRole("heading", { name: "NCM811 电解液配方筛查（PS 路线）" }),
      ).toBeInTheDocument(),
    );
  });

  it("ignores a slow session load that finishes after a newer selection", async () => {
    let resolveRootSession!: (value: Session) => void;
    let resolveRootMessages!: (value: Message[]) => void;
    const childMessages: Message[] = [
      { ...messages[0], id: "m-child", session_id: "s2", content: [{ type: "text", text: "配方会话消息" }] },
    ];
    const api = fakeApi({
      getSession: vi.fn().mockImplementation((id: string) => {
        if (id === "s1") {
          return new Promise<Session>((resolve) => {
            resolveRootSession = resolve;
          });
        }
        return Promise.resolve(childSession);
      }),
      listMessages: vi.fn().mockImplementation((id: string) => {
        if (id === "s1") {
          return new Promise<Message[]>((resolve) => {
            resolveRootMessages = resolve;
          });
        }
        return Promise.resolve(childMessages);
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const lineage = await screen.findByRole("complementary", { name: "会话脉络" });
    fireEvent.click(
      within(lineage).getByRole("button", { name: /NCM811 电解液配方筛查（PS 路线）/ }),
    );
    expect(await screen.findByText("配方会话消息")).toBeInTheDocument();

    await act(async () => {
      resolveRootSession(rootSession);
      resolveRootMessages(messages);
    });

    expect(
      screen.getByRole("heading", { name: "NCM811 电解液配方筛查（PS 路线）" }),
    ).toBeInTheDocument();
    expect(screen.getByText("配方会话消息")).toBeInTheDocument();
    expect(screen.queryByText("找适合高镍三元电解液的成膜添加剂")).not.toBeInTheDocument();
    expect(api.openEventStream).not.toHaveBeenCalledWith(
      "s1",
      expect.any(Function),
      expect.anything(),
    );
  });

  it("never shows framework or AI terminology in the workbench", async () => {
    const api = fakeApi();
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByRole("complementary", { name: "会话脉络" });
    const text = document.body.textContent ?? "";
    expect(text).not.toMatch(/Loop|LLM|MCP|Skill|Agent|HITL|auto_review|EvidenceCard|prompt/i);
  });
});

describe("Workspace reconnect, stop and concurrency", () => {
  it("restores a running session, reconnects from the last persisted event and resumes output", async () => {
    let emit: ((event: SSEEvent) => void) | null = null;
    const runningSession: Session = {
      ...rootSession,
      run_state: "running",
      active_run_id: "r1",
      last_event_id: "10-0",
    };
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue(runningSession),
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);

    const input = await screen.findByPlaceholderText("助手正在处理…");
    expect(input).toBeEnabled();
    expect(api.openEventStream).toHaveBeenCalledWith("s1", expect.any(Function), "10-0");
    expect(screen.getByRole("button", { name: "停止" })).toBeInTheDocument();

    act(() => {
      emit?.(sseEvent("message.delta", { run_id: "r1", delta: "继续" }, "11-0"));
    });
    expect(screen.getByText("继续")).toBeInTheDocument();

    act(() => {
      emit?.(
        sseEvent(
          "message.completed",
          { run_id: "r1", content: [{ type: "text", text: "继续输出完成" }], status: "completed" },
          "12-0",
        ),
      );
      emit?.(
        sseEvent(
          "session.status",
          { tenant_id: "t1", run_id: "r1", status: "idle" },
          "13-0",
        ),
      );
    });
    expect(await screen.findByText("继续输出完成")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("描述你的研发目标…")).toBeEnabled();
  });

  it("refreshes the session and releases the running state when the event stream errors", async () => {
    const captured: {
      source: (EventSource & { onerror: ((event: Event) => void) | null }) | null;
    } = { source: null };
    const runningSession: Session = {
      ...rootSession,
      run_state: "running",
      active_run_id: "r1",
      last_event_id: "10-0",
    };
    const idleSession: Session = { ...runningSession, run_state: "idle", active_run_id: null };
    const getSession = vi
      .fn()
      .mockResolvedValueOnce(runningSession)
      .mockResolvedValueOnce(idleSession);
    const api = fakeApi({
      getSession,
      openEventStream: vi.fn().mockImplementation(() => {
        captured.source = fakeSource() as EventSource & {
          onerror: ((event: Event) => void) | null;
        };
        return captured.source;
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByPlaceholderText("助手正在处理…");
    act(() => {
      captured.source?.onerror?.(new Event("error"));
    });
    await waitFor(() => expect(getSession).toHaveBeenCalledTimes(2));
    expect(await screen.findByPlaceholderText("描述你的研发目标…")).toBeEnabled();
  });

  it("shows an expiry message and refreshes the session list when the session is gone", async () => {
    const captured: {
      source: (EventSource & { onerror: ((event: Event) => void) | null }) | null;
    } = { source: null };
    const runningSession: Session = {
      ...rootSession,
      run_state: "running",
      active_run_id: "r1",
      last_event_id: "10-0",
    };
    const getSession = vi
      .fn()
      .mockResolvedValueOnce(runningSession)
      .mockRejectedValueOnce(new ApiError(404, "NOT_FOUND", "session not found"));
    const listSessions = vi
      .fn()
      .mockResolvedValueOnce([rootSession, childSession])
      .mockResolvedValueOnce([childSession]);
    const api = fakeApi({
      getSession,
      listSessions,
      openEventStream: vi.fn().mockImplementation(() => {
        captured.source = fakeSource() as EventSource & {
          onerror: ((event: Event) => void) | null;
        };
        return captured.source;
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByPlaceholderText("助手正在处理…");
    act(() => {
      captured.source?.onerror?.(new Event("error"));
    });
    expect(await screen.findByText("会话已失效，请重新选择会话")).toBeInTheDocument();
    await waitFor(() => expect(listSessions).toHaveBeenCalledTimes(2));
    expect(captured.source?.close).toHaveBeenCalled();
  });

  it("replays from the beginning when a running session has no persisted cursor yet", async () => {
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue({ ...rootSession, run_state: "running", last_event_id: null }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByPlaceholderText("助手正在处理…");
    expect(api.openEventStream).toHaveBeenCalledWith("s1", expect.any(Function), "0-0");
  });

  it("stops the active run and renders the cancelled partial message", async () => {
    let emit: ((event: SSEEvent) => void) | null = null;
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue({ ...rootSession, run_state: "running", last_event_id: "10-0" }),
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const stop = await screen.findByRole("button", { name: "停止" });
    fireEvent.click(stop);
    await waitFor(() => expect(api.stopRun).toHaveBeenCalledWith("s1"));

    act(() => {
      emit?.(
        sseEvent(
          "message.completed",
          { run_id: "r1", content: [{ type: "text", text: "已输出的部分" }], status: "cancelled" },
          "11-0",
        ),
      );
      emit?.(sseEvent("session.status", { tenant_id: "t1", run_id: "r1", status: "idle" }, "12-0"));
    });
    expect(await screen.findByText("已输出的部分")).toBeInTheDocument();
    expect(screen.getByText("已停止生成")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("描述你的研发目标…")).toBeEnabled();
  });

  it("restores an interrupted session and replays the pending confirmation", async () => {
    let emit: ((event: SSEEvent) => void) | null = null;
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue({
        ...rootSession,
        run_state: "interrupted",
        last_event_id: "10-0",
      }),
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    expect(await screen.findByPlaceholderText("等待您确认后继续…")).toBeDisabled();
    expect(api.openEventStream).toHaveBeenCalledWith("s1", expect.any(Function), "10-0");

    act(() => {
      emit?.(
        sseEvent(
          "interrupt.requested",
          {
            tenant_id: "t1",
            run_id: "r1",
            interrupt_id: "gate-1",
            reviews: [
              {
                tool_call_id: "call-1",
                tool_name: "search_compounds",
                mcp_server: "compound",
                input: { query: "成膜添加剂" },
                reason: "批量检索需您确认",
              },
            ],
          },
          "11-0",
        ),
      );
    });
    expect(await screen.findByText("需要您确认")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "停止" })).not.toBeInTheDocument();
  });

  it("shows a conflict message when the server rejects a message because the session is busy", async () => {
    const api = fakeApi({
      sendMessage: vi.fn().mockRejectedValue(new ApiError(409, "CONFLICT", "session is running")),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const input = await screen.findByPlaceholderText("描述你的研发目标…");
    fireEvent.change(input, { target: { value: "再发一条" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    expect(await screen.findByText("当前会话正在运行，请等待完成或先停止")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("描述你的研发目标…")).toHaveValue("再发一条");
  });

  it.each([
    ["RATE_LIMITED", "too many requests", "操作过于频繁，请 15 秒后重试"],
    ["RUNTIME_CAPACITY_EXCEEDED", "too many concurrent runs", "系统繁忙，运行容量已满，请 15 秒后查看任务状态"],
  ])("explains %s on 429 without losing the draft", async (code, message, expected) => {
    const api = fakeApi({
      sendMessage: vi.fn().mockRejectedValue(new ApiError(429, code, message, 15)),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const input = await screen.findByPlaceholderText("描述你的研发目标…");
    fireEvent.change(input, { target: { value: "再发一条" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    expect(await screen.findByText(expected)).toBeInTheDocument();
    expect(screen.queryByText(message)).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText("描述你的研发目标…")).toHaveValue("再发一条");
  });

  it("counts down after a throttled send without overwriting the next error", async () => {
    const api = fakeApi({
      sendMessage: vi.fn()
        .mockRejectedValueOnce(new ApiError(429, "RATE_LIMITED", "too many requests", 8))
        .mockRejectedValueOnce(new ApiError(429, "RUNTIME_CAPACITY_EXCEEDED", "busy")),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const input = await screen.findByPlaceholderText("描述你的研发目标…");
    const submit = screen.getByRole("button", { name: "发送" });
    vi.useFakeTimers();
    try {
      fireEvent.change(input, { target: { value: "继续" } });
      await act(async () => { fireEvent.click(submit); });
      act(() => vi.advanceTimersByTime(1000));
      expect(screen.getByRole("alert")).toHaveTextContent("操作过于频繁，请 7 秒后重试");
      await act(async () => { fireEvent.click(submit); });
      act(() => vi.advanceTimersByTime(8000));
      expect(screen.getByRole("alert")).toHaveTextContent("系统繁忙，运行容量已满，请稍后查看任务状态");
      expect(input).toHaveValue("继续");
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows a Chinese rate limit message when stopping a run is rate limited", async () => {
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue({ ...rootSession, run_state: "running", last_event_id: "10-0" }),
      stopRun: vi
        .fn()
        .mockRejectedValue(new ApiError(429, "RATE_LIMITED", "too many requests")),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const stop = await screen.findByRole("button", { name: "停止" });
    fireEvent.click(stop);
    expect(await screen.findByText("操作过于频繁，请稍后再试")).toBeInTheDocument();
  });

  it("announces a capacity failure from the event stream once", async () => {
    let emit: ((event: SSEEvent) => void) | undefined;
    const api = fakeApi({
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByPlaceholderText("描述你的研发目标…");
    act(() => {
      emit?.(sseEvent("error", {
        run_id: "r1", code: "RUNTIME_CAPACITY_EXCEEDED", message: "too many concurrent runs",
      }, "11-0"));
      emit?.(sseEvent("session.status", { run_id: "r1", status: "idle" }, "12-0"));
      emit?.(sseEvent("run.completed", {
        run_id: "r1", status: "failed",
        error: { code: "RUNTIME_CAPACITY_EXCEEDED", message: "too many concurrent runs" },
      }, "13-0"));
    });
    expect(screen.getByRole("alert")).toHaveTextContent("系统繁忙，运行容量已满，请稍后查看任务状态");
    expect(screen.queryByText("too many concurrent runs")).not.toBeInTheDocument();
  });

  it("returns to idle after an error event so the user can resend", async () => {
    let emit: ((event: SSEEvent) => void) | null = null;
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue({ ...rootSession, run_state: "running", last_event_id: "10-0" }),
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByPlaceholderText("助手正在处理…");
    act(() => {
      emit?.(sseEvent("error", { run_id: "r1", code: "TIMEOUT", message: "回复生成超时，请重试" }, "11-0"));
    });
    expect(await screen.findByText("回复生成超时，请重试")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("描述你的研发目标…")).toBeEnabled();
  });

  it("keeps an interrupted task locked after 409 when the confirmation endpoint is missing", async () => {
    let emit: ((event: SSEEvent) => void) | null = null;
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue({
        ...rootSession,
        run_state: "interrupted",
        last_event_id: "10-0",
      }),
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
      resumeInterrupt: vi
        .fn()
        .mockRejectedValue(new ApiError(409, "CONFLICT", "interrupt not pending")),
    } as Partial<ApiClient>);
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    expect(await screen.findByPlaceholderText("等待您确认后继续…")).toBeDisabled();

    act(() => {
      emit?.(
        sseEvent(
          "interrupt.requested",
          {
            tenant_id: "t1",
            run_id: "r1",
            interrupt_id: "gate-1",
            reviews: [
              {
                tool_call_id: "call-1",
                tool_name: "search_compounds",
                mcp_server: "compound",
                input: { query: "成膜添加剂" },
                reason: "批量检索需您确认",
              },
            ],
          },
          "11-0",
        ),
      );
    });
    fireEvent.click(await screen.findByRole("button", { name: "确认执行" }));

    expect(await screen.findByText("该确认已处理或已失效")).toBeInTheDocument();
    expect(screen.queryByText("需要您确认")).not.toBeInTheDocument();
    expect(screen.getByLabelText("研发目标")).toBeDisabled();
    expect(screen.getByRole("button", { name: "重新同步确认事项" })).toBeEnabled();
  });

  it("reuses the same idempotency key when retrying the same confirmation", async () => {
    let emit: ((event: SSEEvent) => void) | null = null;
    const resumeInterrupt = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(502, "UPSTREAM_UNAVAILABLE", "down"))
      .mockResolvedValueOnce({ run_id: "r2" });
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue({
        ...rootSession,
        run_state: "interrupted",
        last_event_id: "10-0",
      }),
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
      resumeInterrupt,
    } as Partial<ApiClient>);
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    expect(await screen.findByPlaceholderText("等待您确认后继续…")).toBeDisabled();

    act(() => {
      emit?.(
        sseEvent(
          "interrupt.requested",
          {
            tenant_id: "t1",
            run_id: "r1",
            interrupt_id: "gate-1",
            reviews: [
              {
                tool_call_id: "call-1",
                tool_name: "search_compounds",
                mcp_server: "compound",
                input: { query: "成膜添加剂" },
                reason: "批量检索需您确认",
              },
            ],
          },
          "11-0",
        ),
      );
    });
    fireEvent.click(await screen.findByRole("button", { name: "确认执行" }));
    expect(await screen.findByText("提交确认失败，请重试")).toBeInTheDocument();

    fireEvent.click(await screen.findByRole("button", { name: "确认执行" }));
    await waitFor(() => expect(resumeInterrupt).toHaveBeenCalledTimes(2));
    const firstKey = resumeInterrupt.mock.calls[0]?.[3];
    const secondKey = resumeInterrupt.mock.calls[1]?.[3];
    expect(firstKey).toBeTruthy();
    expect(secondKey).toBe(firstKey);
  });
});


describe("Workspace authoritative confirmation recovery", () => {
  const interrupted: Session = {
    ...rootSession,
    run_state: "interrupted",
    active_run_id: "r1",
    last_event_id: "10-0",
  };
  const running: Session = {
    ...rootSession,
    run_state: "running",
    active_run_id: "r2",
    last_event_id: "12-0",
  };
  const gateReview = {
    tool_call_id: "call-1",
    tool_name: "search_compounds",
    mcp_server: "compound",
    input: { query: "成膜添加剂" },
    reason: "批量检索需您确认",
  };
  const initialConfirmation = {
    confirmation_id: "conf-1",
    interrupt_id: "gate-1",
    run_id: "r1",
    actor_kind: "main_assistant",
    actor_id: "main",
    version: 1,
    reviews: [gateReview],
  };
  const teammateConfirmation = {
    ...initialConfirmation,
    confirmation_id: "conf-teammate",
    interrupt_id: "gate-teammate",
    actor_kind: "teammate",
    actor_id: "teammate:one",
    run_id: "r-teammate",
    reviews: [{ ...gateReview, input: { query: "协作者查询" }, reason: "协作者检索需确认" }],
  };

  it.each(["stop", "confirm", "load"])("counts down after a throttled %s request", async (action) => {
    const throttled = new ApiError(429, "RATE_LIMITED", "too many requests", 3);
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValueOnce(action === "confirm" ? interrupted : { ...rootSession, run_state: "running" })
        .mockRejectedValue(throttled),
      listPendingConfirmations: vi.fn().mockResolvedValue(action === "confirm" ? [initialConfirmation] : []),
      resumeInterrupt: vi.fn().mockRejectedValue(throttled),
      stopRun: vi.fn().mockRejectedValue(throttled),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const button = await screen.findByRole("button", {
      name: action === "confirm" ? "确认执行" : action === "stop" ? "停止" : /NCM811/,
    });
    vi.useFakeTimers();
    try {
      await act(async () => { fireEvent.click(button); });
      act(() => vi.advanceTimersByTime(1000));
      expect(screen.getByRole("alert")).toHaveTextContent("操作过于频繁，请 2 秒后重试");
      act(() => vi.advanceTimersByTime(2000));
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("advances only the submitted card, resets its editor and leaves a teammate gate independent", async () => {
    const resumeInterrupt = vi.fn().mockResolvedValue({ run_id: "r2" });
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue(interrupted),
      listPendingConfirmations: vi.fn().mockResolvedValue([initialConfirmation, teammateConfirmation]),
      resumeInterrupt,
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "编辑参数" }));
    fireEvent.change(screen.getByLabelText("查询参数"), { target: { value: '{"query":"仅主助手"}' } });
    fireEvent.click(screen.getByRole("button", { name: "提交修改" }));
    expect(await screen.findByText("协作者检索需确认")).toBeInTheDocument();
    expect(screen.getByLabelText("研发目标")).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "编辑参数" }));
    expect(screen.getByLabelText("查询参数")).toHaveValue(JSON.stringify({ query: "协作者查询" }, null, 2));
    fireEvent.click(screen.getByRole("button", { name: "提交修改" }));
    await waitFor(() => expect(screen.queryByText("需要您确认")).not.toBeInTheDocument());
    expect(resumeInterrupt).toHaveBeenNthCalledWith(
      2, "s1", "gate-teammate", { action: "edit", args: { query: "协作者查询" }, expectedVersion: 1 },
      expect.any(String),
    );
    expect(resumeInterrupt.mock.calls[0][3]).not.toBe(resumeInterrupt.mock.calls[1][3]);
  });

  it("keeps a newer SSE confirmation when the older HTTP receipt arrives late", async () => {
    let complete!: (value: { run_id: string }) => void;
    let emit!: (event: SSEEvent) => void;
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue(interrupted),
      listPendingConfirmations: vi.fn().mockResolvedValue([initialConfirmation]),
      resumeInterrupt: vi.fn().mockReturnValue(new Promise((resolve) => { complete = resolve; })),
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "确认执行" }));
    act(() => {
      emit(sseEvent("interrupt.resolved", { interrupt_id: "gate-1", action: "confirm" }, "11-0"));
      emit(sseEvent("interrupt.requested", {
        run_id: "r2", interrupt_id: "gate-2", reviews: [{ ...gateReview, reason: "下一项待确认" }],
      }, "12-0"));
    });
    await act(async () => complete({ run_id: "r2" }));
    expect(screen.getByText("下一项待确认")).toBeInTheDocument();
    expect(screen.getByLabelText("研发目标")).toBeDisabled();
    expect(screen.getByRole("button", { name: "确认执行" })).toBeEnabled();
  });

  it("reuses an uncertain request key after switching between two confirmations", async () => {
    const resumeInterrupt = vi.fn().mockRejectedValue(new TypeError("offline"));
    const api = fakeApi({
      getSession: vi.fn().mockImplementation(async (id) => id === "s1" ? interrupted : childSession),
      listPendingConfirmations: vi.fn().mockImplementation(async (id) =>
        id === "s1" ? [initialConfirmation] : [teammateConfirmation],
      ),
      resumeInterrupt,
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    for (const title of [/高镍三元/, /NCM811/, /高镍三元/]) {
      fireEvent.click(await screen.findByRole("button", { name: title }));
      fireEvent.click(await screen.findByRole("button", { name: "确认执行" }));
      expect(await screen.findByText("提交确认失败，请重试")).toBeInTheDocument();
    }
    const [first, other, retry] = resumeInterrupt.mock.calls;
    expect(retry[3]).toBe(first[3]);
    expect(other[3]).not.toBe(first[3]);
  });

  it("reads the current state after 409 even when the decision event arrived first", async () => {
    let emit!: (event: SSEEvent) => void;
    let conflict!: (err: ApiError) => void;
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValueOnce(interrupted).mockResolvedValue({ ...rootSession, run_state: "idle" }),
      listPendingConfirmations: vi.fn().mockResolvedValueOnce([initialConfirmation]).mockResolvedValue([]),
      resumeInterrupt: vi.fn().mockReturnValue(new Promise((_resolve, reject) => { conflict = reject; })),
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "拒绝执行" }));
    act(() => emit(sseEvent("interrupt.resolved", { interrupt_id: "gate-1", action: "confirm" }, "11-0")));
    await act(async () => conflict(new ApiError(409, "CONFLICT", "claimed")));
    expect(screen.getByPlaceholderText("描述你的研发目标…")).toBeEnabled();
  });

  it("does not replace a live decision from another tab with a slow 409 snapshot", async () => {
    let emit!: (event: SSEEvent) => void;
    let finish!: (value: Session) => void;
    const getSession = vi.fn().mockResolvedValueOnce(interrupted)
      .mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const api = fakeApi({
      getSession,
      listPendingConfirmations: vi.fn().mockResolvedValue([initialConfirmation]),
      resumeInterrupt: vi.fn().mockRejectedValue(new ApiError(409, "CONFLICT", "claimed")),
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "拒绝执行" }));
    await waitFor(() => expect(getSession).toHaveBeenCalledTimes(2));
    act(() => emit(sseEvent("interrupt.resolved", { interrupt_id: "gate-1", action: "confirm" }, "11-0")));
    await act(async () => finish(interrupted));
    expect(screen.queryByText("需要您确认")).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText("助手正在处理…")).toBeEnabled();
  });

  it("rereads a conflicted gate when an unrelated teammate event races its snapshot", async () => {
    let emit!: (event: SSEEvent) => void;
    let finish!: (value: Session) => void;
    const getSession = vi.fn().mockResolvedValueOnce(interrupted)
      .mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValue({ ...rootSession, run_state: "idle" });
    const listPendingConfirmations = vi.fn().mockResolvedValueOnce([initialConfirmation])
      .mockResolvedValueOnce([initialConfirmation]).mockResolvedValue([teammateConfirmation]);
    const api = fakeApi({
      getSession, listPendingConfirmations,
      resumeInterrupt: vi.fn().mockRejectedValue(new ApiError(409, "CONFLICT", "claimed")),
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "拒绝执行" }));
    await waitFor(() => expect(getSession).toHaveBeenCalledTimes(2));
    act(() => emit(sseEvent("interrupt.requested", teammateConfirmation, "11-0")));
    await act(async () => finish(interrupted));
    expect(getSession).toHaveBeenCalledTimes(3);
    expect(listPendingConfirmations).toHaveBeenCalledTimes(3);
    expect(screen.getByText("协作者检索需确认")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("描述你的研发目标…")).toBeEnabled();
  });

  it("restores an interrupted decision after a conflict and preserves the current edit", async () => {
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue(interrupted),
      listPendingConfirmations: vi.fn().mockResolvedValue([initialConfirmation]),
      resumeInterrupt: vi.fn().mockRejectedValue(new ApiError(409, "CONFLICT", "busy")),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "编辑参数" }));
    fireEvent.change(screen.getByLabelText("查询参数"), { target: { value: '{"query":"保留修改"}' } });
    fireEvent.click(screen.getByRole("button", { name: "提交修改" }));
    expect(await screen.findByText("该事项仍需确认，请核对后重试")).toBeInTheDocument();
    expect(screen.getByLabelText("查询参数")).toHaveValue('{"query":"保留修改"}');
    expect(screen.getByLabelText("研发目标")).toBeDisabled();
    expect(screen.getByRole("button", { name: "提交修改" })).toBeEnabled();
  });

  it("offers a read-only retry if a 409 refresh fails, then unlocks on authoritative idle", async () => {
    const resumeInterrupt = vi.fn().mockRejectedValue(new ApiError(409, "CONFLICT", "claimed"));
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValueOnce(interrupted).mockResolvedValue({ ...rootSession, run_state: "idle" }),
      listPendingConfirmations: vi.fn().mockResolvedValueOnce([initialConfirmation])
        .mockRejectedValueOnce(new TypeError("offline")).mockResolvedValue([]),
      resumeInterrupt,
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "确认执行" }));
    const retry = await screen.findByRole("button", { name: "重新同步确认事项" });
    expect(screen.getByRole("button", { name: "确认执行" })).toBeDisabled();
    expect(screen.getByLabelText("研发目标")).toBeDisabled();
    fireEvent.click(retry);
    expect(await screen.findByPlaceholderText("描述你的研发目标…")).toBeEnabled();
    expect(screen.queryByText("需要您确认")).not.toBeInTheDocument();
    expect(resumeInterrupt).toHaveBeenCalledTimes(1);
  });

  it("ignores a late 409 without disabling the newly selected session or refreshing the old one", async () => {
    let conflict!: (err: ApiError) => void;
    const getSession = vi.fn().mockImplementation(async (id) => id === "s1" ? interrupted : childSession);
    const api = fakeApi({
      getSession,
      listPendingConfirmations: vi.fn().mockImplementation(async (id) =>
        id === "s1" ? [initialConfirmation] : [teammateConfirmation],
      ),
      resumeInterrupt: vi.fn().mockReturnValue(new Promise((_resolve, reject) => { conflict = reject; })),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "确认执行" }));
    fireEvent.click(screen.getByRole("button", { name: /NCM811/ }));
    expect(await screen.findByText("协作者检索需确认")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "确认执行" })).toBeEnabled();
    await act(async () => conflict(new ApiError(409, "CONFLICT", "stale")));
    expect(screen.getByText("协作者检索需确认")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(getSession).toHaveBeenCalledTimes(2);
  });

  it("reconciles a successful retry whose original run already finished in another tab", async () => {
    const resumeInterrupt = vi.fn().mockRejectedValueOnce(new TypeError("offline"))
      .mockResolvedValue({ run_id: "r2" });
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValueOnce(interrupted).mockResolvedValue({ ...rootSession, run_state: "idle" }),
      listPendingConfirmations: vi.fn().mockResolvedValueOnce([initialConfirmation]).mockResolvedValue([]),
      resumeInterrupt,
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "拒绝执行" }));
    expect(await screen.findByText("提交确认失败，请重试")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "拒绝执行" }));
    expect(await screen.findByPlaceholderText("描述你的研发目标…")).toBeEnabled();
    expect(resumeInterrupt.mock.calls[1][3]).toBe(resumeInterrupt.mock.calls[0][3]);
    expect(screen.queryByText("需要您确认")).not.toBeInTheDocument();
  });

  it("refetches authoritative session state after a 409 instead of guessing idle", async () => {
    let latestSession: Session = interrupted;
    let latestPending: unknown[] = [initialConfirmation];
    const getSession = vi.fn().mockImplementation(() => Promise.resolve(latestSession));
    const listPendingConfirmations = vi
      .fn()
      .mockImplementation(() => Promise.resolve(latestPending));
    const api = fakeApi({
      getSession,
      listPendingConfirmations,
      resumeInterrupt: vi
        .fn()
        .mockRejectedValue(new ApiError(409, "CONFLICT", "interrupt not pending")),
    } as Partial<ApiClient>);
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    expect(await screen.findByText("需要您确认")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("等待您确认后继续…")).toBeDisabled();
    latestSession = running;
    latestPending = [];
    fireEvent.click(screen.getByRole("button", { name: "确认执行" }));

    expect(await screen.findByText("该确认已处理或已失效")).toBeInTheDocument();
    await waitFor(() => expect(getSession).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(listPendingConfirmations).toHaveBeenCalledTimes(2));
    expect(screen.queryByText("需要您确认")).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText("助手正在处理…")).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("描述你的研发目标…")).not.toBeInTheDocument();
  });

  it("restores a newer pending confirmation returned by the 409 refetch", async () => {
    let latestPending: unknown[] = [initialConfirmation];
    const getSession = vi.fn().mockResolvedValue(interrupted);
    const listPendingConfirmations = vi
      .fn()
      .mockImplementation(() => Promise.resolve(latestPending));
    const api = fakeApi({
      getSession,
      listPendingConfirmations,
      resumeInterrupt: vi
        .fn()
        .mockRejectedValue(new ApiError(409, "CONFLICT", "interrupt version changed")),
    } as Partial<ApiClient>);
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    expect(await screen.findByText("需要您确认")).toBeInTheDocument();
    latestPending = [
      {
        confirmation_id: "conf-next",
        interrupt_id: "gate-next",
        run_id: "r1",
        actor_kind: "main_assistant",
        actor_id: "main",
        version: 3,
        reviews: [
          {
            ...gateReview,
            tool_call_id: "call-next",
            reason: "新版确认仍需您决定",
          },
        ],
      },
    ];
    fireEvent.click(screen.getByRole("button", { name: "确认执行" }));

    expect(await screen.findByText("新版确认仍需您决定")).toBeInTheDocument();
    expect(await screen.findByText("该确认已处理或已失效")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("等待您确认后继续…")).toBeDisabled();
  });

  it("uses a distinct idempotency key when the confirmation decision changes", async () => {
    let emit: ((event: SSEEvent) => void) | null = null;
    const resumeInterrupt = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(502, "UPSTREAM_UNAVAILABLE", "down"))
      .mockRejectedValueOnce(new ApiError(502, "UPSTREAM_UNAVAILABLE", "down"))
      .mockRejectedValueOnce(new TypeError("offline"))
      .mockRejectedValueOnce(new TypeError("offline"))
      .mockResolvedValueOnce({ run_id: "r2" });
    const api = fakeApi({
      getSession: vi.fn().mockResolvedValue(interrupted),
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
      resumeInterrupt,
    } as Partial<ApiClient>);
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    expect(await screen.findByPlaceholderText("等待您确认后继续…")).toBeDisabled();
    act(() => {
      emit?.(
        sseEvent(
          "interrupt.requested",
          {
            tenant_id: "t1",
            run_id: "r1",
            interrupt_id: "gate-1",
            reviews: [gateReview],
          },
          "11-0",
        ),
      );
    });
    fireEvent.click(await screen.findByRole("button", { name: "确认执行" }));
    expect(await screen.findByText("提交确认失败，请重试")).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "确认执行" }));
    await waitFor(() => expect(resumeInterrupt).toHaveBeenCalledTimes(2));
    const retryKey = resumeInterrupt.mock.calls[1]?.[3];
    expect(retryKey).toBe(resumeInterrupt.mock.calls[0]?.[3]);

    expect(await screen.findByText("提交确认失败，请重试")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "编辑参数" }));
    fireEvent.change(screen.getByLabelText("查询参数"), {
      target: { value: '{"query": "改过的查询"}' },
    });
    fireEvent.click(screen.getByRole("button", { name: "提交修改" }));
    await waitFor(() => expect(resumeInterrupt).toHaveBeenCalledTimes(3));
    const editedKey = resumeInterrupt.mock.calls[2]?.[3];
    expect(editedKey).toBeTruthy();
    expect(editedKey).not.toBe(retryKey);
    expect(resumeInterrupt.mock.calls[2]?.[2]).toMatchObject({
      action: "edit",
      args: { query: "改过的查询" },
    });
    await screen.findByText("提交确认失败，请重试");
    fireEvent.change(screen.getByLabelText("查询参数"), { target: { value: '{"query":"再次修改"}' } });
    fireEvent.click(screen.getByRole("button", { name: "提交修改" }));
    await screen.findByText("提交确认失败，请重试");
    fireEvent.click(screen.getByRole("button", { name: "取消编辑" }));
    fireEvent.click(screen.getByRole("button", { name: "拒绝执行" }));
    await waitFor(() => expect(resumeInterrupt).toHaveBeenCalledTimes(5));
    expect(new Set(resumeInterrupt.mock.calls.map((call) => call[3])).size).toBe(4);
  });
});
