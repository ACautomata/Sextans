import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  type ApiClient,
  type TeamBoard,
  type Session,
  type SSEEvent,
  type User,
} from "@sextans/api-client";
import { Workspace } from "./components/Workspace";

const user: User = {
  id: "u1", tenant_id: "t1", username: "lin", display_name: "林工", role: "member",
};
const task: Session = {
  id: "s1", tenant_id: "t1", user_id: user.id, kind: "research_task", stage: null,
  title: "当前任务", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null, run_state: "running", active_run_id: "run", last_event_id: "10-0",
};
const other: Session = { ...task, id: "s2", title: "另一个任务", run_state: "idle", active_run_id: null };
const board: TeamBoard = {
  tasks: [], messages: [{
    id: "team-message", sender_actor_id: "main", recipient_actor_id: "teammate:one",
    causal_id: null, correlation_id: "a1", research_task_id: task.id, task_id: "t1", record_refs: [],
    content: "团队消息仅显示一次", created_at: task.created_at,
  }],
};

async function openWorkspace(overrides: Partial<ApiClient> = {}) {
  const listSessions = vi.fn().mockResolvedValue([task, other]);
  const getSession = vi.fn<ApiClient["getSession"]>().mockImplementation(async (id) =>
    id === task.id ? task : other,
  );
  const openEventStream = vi.fn<ApiClient["openEventStream"]>().mockImplementation(() =>
    ({ close: vi.fn(), readyState: 0 } as unknown as EventSource),
  );
  const api = {
    listSessions, getSession, openEventStream,
    listMessages: vi.fn().mockResolvedValue([]),
    listPendingConfirmations: vi.fn().mockResolvedValue([]),
    ...overrides,
  } as unknown as ApiClient;
  const view = render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
  await waitFor(() => expect(openEventStream).toHaveBeenCalled());
  const source = openEventStream.mock.results[0].value as EventSource;
  const emit = (type: SSEEvent["type"], data: SSEEvent["data"], cursor: string) =>
    openEventStream.mock.calls[0][1]({
      type, data, cursor, id: `event-${cursor}`, session_id: task.id,
      created_at: task.created_at, schema_version: "1",
    });
  return {
    ...view, listSessions, getSession, openEventStream, source, emit,
    disconnect: () => source.onerror?.(new Event("error")),
    reconnect: () => source.onopen?.(new Event("open")),
  };
}

beforeEach(() => window.localStorage.clear());

describe("Workspace event stream recovery", () => {
  it("starts the stream and restores messages without waiting for slow archive reads", async () => {
    const getRawArchive = vi.fn().mockReturnValue(new Promise(() => {}));
    const listMessages = vi.fn().mockResolvedValue([]);
    const { disconnect, reconnect, getSession, openEventStream } = await openWorkspace({
      getRawArchive, listMessages,
    });
    expect(openEventStream).toHaveBeenCalledTimes(1);
    getSession.mockRejectedValueOnce(new TypeError("offline"));
    await act(async () => disconnect());
    getSession.mockResolvedValueOnce({ ...task, run_state: "idle", active_run_id: null });
    listMessages.mockResolvedValueOnce([{
      id: "restored", session_id: task.id, seq: 1, role: "assistant",
      content: [{ type: "text", text: "断线期间的最终结果" }], status: "completed",
    }]);
    await act(async () => reconnect());
    expect(await screen.findByText("断线期间的最终结果")).toBeVisible();
    expect(screen.getByLabelText("研发目标")).toBeEnabled();
    expect(getRawArchive).toHaveBeenCalledTimes(2);
  });

  it.each([new TypeError("offline"), new ApiError(503, "UNAVAILABLE", "restart")])(
    "keeps native reconnection and the current draft during %s",
    async (failure) => {
      const { source, disconnect, getSession, listSessions } = await openWorkspace();
      const composer = screen.getByLabelText("研发目标");
      fireEvent.change(composer, { target: { value: "草稿" } });
      getSession.mockRejectedValueOnce(failure);
      await act(async () => disconnect());
      expect(source.close).not.toHaveBeenCalled();
      expect(listSessions).toHaveBeenCalledTimes(1);
      expect(screen.getByText(/正在重新连接/)).toBeVisible();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(composer).toHaveValue("草稿");
    },
  );

  it.each([401, 403, 404])("closes only the invalid task and refreshes the list on %i", async (status) => {
    const { source, disconnect, getSession, listSessions, emit } = await openWorkspace();
    getSession.mockRejectedValueOnce(new ApiError(status, "UNAVAILABLE", "gone"));
    listSessions.mockResolvedValueOnce([other]);
    await act(async () => disconnect());
    expect(screen.getByText("会话已失效，请重新选择会话")).toBeVisible();
    expect(screen.queryByText(/正在重新连接/)).toBeNull();
    expect(source.close).toHaveBeenCalledTimes(1);
    expect(listSessions).toHaveBeenCalledTimes(2);
    act(() => {
      emit("message.delta", { delta: "过期消息" }, "11-0");
      disconnect();
    });
    expect(screen.queryByText("过期消息")).toBeNull();
    expect(getSession).toHaveBeenCalledTimes(2);
  });

  it("ignores old streams and probes after selecting a different session", async () => {
    const { source, disconnect, getSession, openEventStream, emit } = await openWorkspace();
    let fail!: (error: unknown) => void;
    getSession.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
    act(() => disconnect());
    fireEvent.click(screen.getByRole("button", { name: /另一个任务/ }));
    await waitFor(() => expect(openEventStream).toHaveBeenCalledTimes(2));
    await act(async () => {
      emit("message.delta", { delta: "旧消息" }, "11-0");
      disconnect();
      fail(new ApiError(404, "NOT_FOUND", "gone"));
    });
    expect(source.close).toHaveBeenCalledTimes(1);
    expect(openEventStream.mock.results[1].value.close).not.toHaveBeenCalled();
    expect(screen.queryByText(/旧消息|会话已失效|正在重新连接/)).toBeNull();
    expect(screen.getByPlaceholderText("描述你的研发目标…")).toBeEnabled();
  });

  it("syncs the latest projections on open and rejects a late error from the earlier probe", async () => {
    const getTeamBoard = vi.fn().mockResolvedValue({ tasks: [], messages: [] });
    const listPendingConfirmations = vi.fn().mockResolvedValue([]);
    const listMessages = vi.fn().mockResolvedValue([]);
    const { source, disconnect, reconnect, getSession, emit } = await openWorkspace({
      getTeamBoard, listPendingConfirmations, listMessages,
    });
    let fail!: (error: unknown) => void;
    getSession.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
    act(() => {
      emit("message.delta", { run_id: "run", delta: "断线前的片段" }, "11-0");
      disconnect();
    });
    getSession.mockResolvedValueOnce({
      ...task, run_state: "interrupted", last_event_id: "12-0",
    });
    const content = [{ type: "text", text: "断线期间完成" }];
    listMessages.mockResolvedValueOnce([{
      id: "m1", session_id: task.id, seq: 1, role: "assistant", content, event_id: "event-12-0",
      created_at: task.created_at, artifact_refs: [], skill_activations: ["molecule-screening"],
    }]);
    listPendingConfirmations.mockResolvedValueOnce([{
      confirmation_id: "c1", interrupt_id: "g1", run_id: "run", version: 1,
      actor_kind: "main_assistant", actor_id: "main", reviews: [{
        tool_call_id: "call", tool_name: "search_compounds", mcp_server: "compound",
        input: {}, reason: "查询前请确认范围",
      }],
    }]);
    getTeamBoard.mockResolvedValueOnce({
      tasks: [{
        id: "t1", title: "恢复的团队任务", creator_actor_id: "main", status: "ready",
        dependencies: [], version: 2, updated_at: task.updated_at,
      }],
      messages: [],
    });
    await act(async () => reconnect());
    await act(async () => fail(new ApiError(404, "NOT_FOUND", "gone")));
    expect(screen.queryByText(/断线前的片段|会话已失效|正在重新连接/)).toBeNull();
    expect(screen.getByText("需要您确认")).toBeVisible();
    expect(screen.getByText("分子筛查")).toBeVisible();
    expect(screen.getByText("恢复的团队任务")).toBeVisible();
    expect(screen.getByPlaceholderText("等待您确认后继续…")).toBeDisabled();
    act(() => {
      emit("message.completed", { run_id: "run", content }, "12-0");
      emit("session.status", { status: "idle" }, "11-0");
    });
    expect(screen.getAllByText("断线期间完成")).toHaveLength(1);
    expect(screen.getByPlaceholderText("等待您确认后继续…")).toBeDisabled();
    expect(source.close).not.toHaveBeenCalled();
  });

  it("reopens a browser-terminated stream from its last frame, ignoring later callbacks from the old source", async () => {
    const { source, openEventStream, disconnect, emit, getSession, unmount } = await openWorkspace();
    vi.useFakeTimers();
    try {
      act(() => emit("message.delta", { delta: "断点" }, "11-0"));
      Object.assign(source, { readyState: 2 });
      getSession.mockRejectedValueOnce(new ApiError(502, "UNAVAILABLE", "restart"));
      await act(async () => disconnect());
      await act(async () => vi.advanceTimersByTimeAsync(5_000));
      expect(openEventStream).toHaveBeenCalledTimes(2);
      expect(openEventStream).toHaveBeenLastCalledWith(task.id, expect.any(Function), "11-0");
      const replacement = openEventStream.mock.results[1].value as EventSource;
      await act(async () => {
        replacement.onopen?.(new Event("open"));
        emit("message.delta", { delta: "旧流" }, "12-0");
        disconnect();
      });
      expect(screen.getByText("断点")).toBeVisible();
      expect(screen.queryByText(/旧流|正在重新连接/)).toBeNull();
      expect(replacement.close).not.toHaveBeenCalled();
      Object.assign(replacement, { readyState: 2 });
      await act(async () => replacement.onerror?.(new Event("error")));
      unmount();
      await vi.advanceTimersByTimeAsync(5_000);
      expect(openEventStream).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("retains the working source and draft if the browser comes online before the API", async () => {
    const { source, getSession, openEventStream } = await openWorkspace();
    const input = screen.getByLabelText("研发目标");
    fireEvent.change(input, { target: { value: "恢复网络前的草稿" } });
    getSession.mockRejectedValueOnce(new TypeError("offline"));
    await act(async () => {
      window.dispatchEvent(new Event("offline"));
      window.dispatchEvent(new Event("online"));
    });
    expect(source.close).not.toHaveBeenCalled();
    expect(openEventStream).toHaveBeenCalledTimes(1);
    expect(screen.getByPlaceholderText("助手正在处理…")).toHaveValue("恢复网络前的草稿");
    expect(screen.queryByText("无法加载历史消息")).toBeNull();
  });

  it("ignores replay already covered by the persisted cursor, including late errors and deltas", async () => {
    const { disconnect, reconnect, getSession, emit } = await openWorkspace();
    getSession.mockRejectedValueOnce(new TypeError("offline"));
    await act(async () => disconnect());
    getSession.mockResolvedValueOnce({
      ...task, run_state: "idle", active_run_id: null, last_event_id: "21-0",
    });
    await act(async () => reconnect());
    act(() => {
      emit("message.delta", { delta: "旧输出" }, "15-0");
      emit("session.status", { status: "running" }, "20-0");
      emit("error", { message: "旧错误" }, "21-0");
    });
    expect(screen.queryByText(/旧输出|旧错误/)).toBeNull();
    expect(screen.getByPlaceholderText("描述你的研发目标…")).toBeEnabled();
  });

  it("replays missed activity before a persisted assistant message without regressing the main run", async () => {
    const listMessages = vi.fn().mockResolvedValue([]);
    const { disconnect, reconnect, getSession, emit } = await openWorkspace({ listMessages });
    const content = [{ type: "text", text: "主助手的最终回复" }];
    getSession.mockResolvedValue({ ...task, run_state: "idle", active_run_id: null, last_event_id: "19-0" });
    listMessages.mockResolvedValue([{
      id: "persisted", session_id: task.id, seq: 1, role: "assistant", event_id: "event-19-0",
      content, created_at: task.created_at, artifact_refs: [], skill_activations: [],
    }]);
    await act(async () => disconnect());
    await act(async () => reconnect());
    act(() => {
      emit("session.status", {
        actor_kind: "teammate", actor_id: "teammate:one", run_id: "mate", status: "executing",
      }, "11-0");
      emit("message.completed", { run_id: "mate", content: [{ type: "text", text: "独立检索完成" }] }, "12-0");
      emit("memory.index.suggested", {
        suggestion_id: "sugg", event_id: "suggestion", summary: "恢复记忆建议",
      }, "13-0");
      emit("tool_call.completed", {
        tool_call_id: "call", tool_name: "search_compounds", review_result: "allow", status: "success",
      }, "14-0");
      emit("session.status", { status: "running" }, "15-0");
      emit("operation.waiting", { operation_ids: ["old"] }, "16-0");
      emit("interrupt.requested", { interrupt_id: "old", run_id: "run", reviews: [] }, "17-0");
      emit("message.delta", { delta: "旧的片段" }, "18-0");
      emit("message.completed", { run_id: "run", content }, "19-0");
    });
    expect(screen.getByText("独立检索完成")).toBeVisible();
    expect(screen.getByText("协作者回复")).toBeVisible();
    expect(screen.getByText("发现可保存的记忆依据")).toBeVisible();
    expect(screen.getByText("已放行")).toBeVisible();
    expect(screen.getAllByText("主助手的最终回复")).toHaveLength(1);
    expect(screen.queryByText(/旧的片段|需要您确认/)).toBeNull();
    expect(screen.getByPlaceholderText("描述你的研发目标…")).toBeEnabled();
  });

  it("reopens a terminated SSE connection from the delivered frame rather than the message history", async () => {
    const { source, openEventStream, disconnect, emit, getSession } = await openWorkspace();
    vi.useFakeTimers();
    try {
      act(() => emit("message.delta", { delta: "已收到" }, "11-0"));
      Object.assign(source, { readyState: 2 });
      getSession.mockResolvedValueOnce({ ...task, last_event_id: "19-0" });
      await act(async () => disconnect());
      await act(async () => vi.advanceTimersByTimeAsync(5_000));
      expect(openEventStream).toHaveBeenLastCalledWith(task.id, expect.any(Function), "11-0");
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not roll back new frames when a reconnect snapshot settles late", async () => {
    const listMessages = vi.fn().mockResolvedValue([]);
    const { disconnect, reconnect, getSession, emit } = await openWorkspace({ listMessages });
    getSession.mockRejectedValueOnce(new TypeError("offline"));
    await act(async () => disconnect());
    let resolve!: (messages: never[]) => void;
    listMessages.mockReturnValueOnce(new Promise<never[]>((done) => { resolve = done; }));
    await act(async () => reconnect());
    act(() => {
      emit("message.completed", { content: [{ type: "text", text: "最新回复" }] }, "12-0");
      emit("session.status", { status: "waiting" }, "13-0");
      emit("operation.waiting", { operation_ids: ["op-1"] }, "14-0");
    });
    await act(async () => resolve([]));
    expect(screen.getByText("最新回复")).toBeVisible();
    expect(screen.getByRole("button", { name: "取消等待" })).toBeVisible();
  });

  it("does not subscribe after the workspace unmounts during the initial read", async () => {
    let resolve!: (value: Session) => void;
    const api = {
      listSessions: vi.fn().mockResolvedValue([task]),
      getSession: vi.fn().mockReturnValue(new Promise<Session>((done) => { resolve = done; })),
      listMessages: vi.fn().mockResolvedValue([]),
      openEventStream: vi.fn().mockReturnValue({ close: vi.fn() }),
    } as unknown as ApiClient;
    const { unmount } = render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await waitFor(() => expect(api.getSession).toHaveBeenCalled());
    unmount();
    await act(async () => resolve(task));
    expect(api.openEventStream).not.toHaveBeenCalled();
  });

  it("shows a submitted message once even when recovery reads it before the POST returns", async () => {
    let acknowledge!: (value: Awaited<ReturnType<ApiClient["sendMessage"]>>) => void;
    const sendMessage = vi.fn().mockReturnValue(new Promise((done) => { acknowledge = done; }));
    const listMessages = vi.fn().mockResolvedValue([]);
    const { disconnect } = await openWorkspace({ sendMessage, listMessages });
    fireEvent.change(screen.getByLabelText("研发目标"), { target: { value: "先到达的消息" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    const receipt: Awaited<ReturnType<ApiClient["sendMessage"]>> = {
      message: {
        id: "m1", session_id: task.id, seq: 1, role: "user",
        content: [{ type: "text", text: "先到达的消息" }], artifact_refs: [],
        skill_activations: [], created_at: task.created_at,
      },
      run_id: "run",
    };
    listMessages.mockResolvedValueOnce([receipt.message]);
    await act(async () => disconnect());
    expect(screen.getAllByText("先到达的消息")).toHaveLength(1);
    await act(async () => acknowledge(receipt));
    expect(screen.getAllByText("先到达的消息")).toHaveLength(1);
  });

  it("matches optimistic messages by request identity across concurrent tabs, even when sequence changes", async () => {
    const sendMessage = vi.fn().mockReturnValue(new Promise(() => {}));
    const listMessages = vi.fn().mockResolvedValue([]);
    const { disconnect, reconnect } = await openWorkspace({ sendMessage, listMessages });
    const prompt = "相同指令";
    fireEvent.change(screen.getByLabelText("研发目标"), { target: { value: prompt } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    const remote = {
      id: "remote", session_id: task.id, seq: 1, role: "user", event_id: "user:s1:other",
      content: [{ type: "text", text: prompt }], artifact_refs: [], skill_activations: [], created_at: task.created_at,
    };
    listMessages.mockResolvedValueOnce([remote]);
    await act(async () => disconnect());
    expect(screen.getAllByText(prompt)).toHaveLength(2);
    const local = { ...remote, id: "local", seq: 2, event_id: `user:s1:${sendMessage.mock.calls[0][2]}` };
    listMessages.mockResolvedValueOnce([remote, local]);
    await act(async () => reconnect());
    expect(screen.getAllByText(prompt)).toHaveLength(2);
  });

  it.each([new TypeError("lost response"), new ApiError(429, "RUNTIME_CAPACITY_EXCEEDED", "busy")])(
    "retries an unacknowledged draft with its original key and permits a new identical prompt after %s",
    async (failure) => {
      const sendMessage = vi.fn().mockRejectedValueOnce(failure);
      const listMessages = vi.fn().mockResolvedValue([]);
      const { disconnect } = await openWorkspace({ sendMessage, listMessages });
      const input = screen.getByLabelText("研发目标");
      const submit = () => fireEvent.click(screen.getByRole("button", { name: "发送" }));
      const prompt = "重复核验";
      fireEvent.change(input, { target: { value: prompt } });
      await act(async () => { submit(); });
      expect(input).toHaveValue(prompt);
      const key = sendMessage.mock.calls[0][2];
      const message = {
        id: "original", session_id: task.id, seq: 1, role: "user", event_id: `user:s1:${key}`,
        content: [{ type: "text", text: prompt }], artifact_refs: [], skill_activations: [], created_at: task.created_at,
      };
      listMessages.mockResolvedValueOnce([message]);
      await act(async () => disconnect());
      let finish!: () => void;
      sendMessage.mockReturnValueOnce(new Promise((done) => { finish = () => done({ message, run_id: "run" }); }));
      submit();
      expect(sendMessage).toHaveBeenLastCalledWith(task.id, prompt, key);
      expect(screen.getAllByText(prompt)).toHaveLength(1);
      await act(async () => finish());
      fireEvent.change(input, { target: { value: prompt } });
      sendMessage.mockReturnValueOnce(new Promise(() => {}));
      submit();
      expect(sendMessage.mock.calls[2][2]).not.toBe(key);
      expect(screen.getAllByText(prompt)).toHaveLength(2);
    },
  );

  it("keeps only partial teammate replies from runs still executing in the reconnect snapshot", async () => {
    const listTeammates = vi.fn().mockResolvedValue([]);
    const { emit, disconnect, reconnect } = await openWorkspace({ listTeammates });
    const actors = ["done", "new", "active"].map((id) => ({
      id, name: id, actor_kind: "teammate", actor_id: `teammate:${id}`, run_id: id, status: "executing",
      tools: [], raw_record_refs: [], context_refs: [],
    }));
    await act(async () => {
      actors.forEach((actor, i) => emit("message.delta", { ...actor, delta: `正在检索-${actor.id}` }, `${11 + i}-0`));
    });
    await act(async () => disconnect());
    expect(screen.getAllByText(/正在检索-/)).toHaveLength(3);
    listTeammates.mockResolvedValue([
      { ...actors[0], status: "completed" }, { ...actors[1], run_id: "later" }, actors[2],
    ]);
    await act(async () => reconnect());
    expect(screen.queryByText(/正在检索-(done|new)/)).toBeNull();
    expect(screen.getByText("正在检索-active")).toBeVisible();
    act(() => {
      emit("message.completed", { run_id: "active", content: [{ type: "text", text: "检索完成" }] }, "14-0");
    });
    expect(screen.queryByText("正在检索-active")).toBeNull();
    expect(screen.getByText("协作者回复")).toBeVisible();
  });

  it("keeps the first operation replayable when the stream drops before its first frame", async () => {
    const getSession = vi.fn().mockResolvedValue({ ...task, last_event_id: null, active_run_id: null, run_state: "idle" });
    const { openEventStream } = await openWorkspace({ getSession });
    expect(openEventStream).toHaveBeenCalledWith(task.id, expect.any(Function), "0-0");
  });

  it("keeps a new session draft when an old message fails", async () => {
    let fail!: (error: unknown) => void;
    const sendMessage = vi.fn().mockReturnValue(new Promise((_, reject) => { fail = reject; }));
    const { openEventStream } = await openWorkspace({ sendMessage });
    fireEvent.change(screen.getByLabelText("研发目标"), { target: { value: "旧消息" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    fireEvent.click(screen.getByRole("button", { name: /另一个任务/ }));
    await waitFor(() => expect(openEventStream).toHaveBeenCalledTimes(2));
    fireEvent.change(screen.getByLabelText("研发目标"), { target: { value: "新草稿" } });
    await act(async () => fail(new TypeError("offline")));
    expect(screen.getByLabelText("研发目标")).toHaveValue("新草稿");
    expect(screen.queryByText("发送失败")).toBeNull();
    expect(screen.getByRole("button", { name: "发送" })).toBeEnabled();
  });

  it("does not expose stale context or overwrite a newer selection with a late expiry refresh", async () => {
    const getTeamBoard = vi.fn().mockResolvedValueOnce(board).mockResolvedValue({ tasks: [], messages: [] });
    const { listSessions, getSession, disconnect, openEventStream } = await openWorkspace({ getTeamBoard });
    let resolve!: (list: Session[]) => void;
    listSessions.mockReturnValueOnce(new Promise<Session[]>((done) => { resolve = done; }));
    getSession.mockRejectedValueOnce(new ApiError(403, "FORBIDDEN", "gone"));
    await act(async () => disconnect());
    expect(screen.queryAllByText(/团队消息仅显示一次/)).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: /另一个任务/ }));
    await waitFor(() => expect(openEventStream).toHaveBeenCalledTimes(2));
    await act(async () => resolve([]));
    expect(screen.getByRole("heading", { name: "另一个任务" })).toBeVisible();
  });

  it("reconciles team messages and partial text when the main run changed offline", async () => {
    const getTeamBoard = vi.fn().mockResolvedValueOnce({ tasks: [], messages: [] }).mockResolvedValue(board);
    const { emit, disconnect, reconnect, getSession } = await openWorkspace({ getTeamBoard });
    act(() => {
      emit("team.board.updated", { message: board.messages[0] }, "11-0");
      emit("message.delta", { run_id: "run", delta: "上次运行中的片段" }, "12-0");
    });
    await act(async () => disconnect());
    expect(getTeamBoard).toHaveBeenCalledTimes(1);
    getSession.mockResolvedValueOnce({ ...task, active_run_id: "run-2" });
    await act(async () => reconnect());
    expect(screen.queryByText("上次运行中的片段")).toBeNull();
    expect(screen.getAllByText("团队定向消息")).toHaveLength(1);
  });

  it("keeps the current run independent from a delayed stop response on a previous selection", async () => {
    let finish!: () => void;
    const stopRun = vi.fn().mockReturnValue(new Promise((resolve) => {
      finish = () => resolve({ cancelled: false });
    }));
    const { getSession, openEventStream } = await openWorkspace({ stopRun });
    fireEvent.click(screen.getByRole("button", { name: "停止" }));
    getSession.mockResolvedValueOnce({ ...other, run_state: "running" });
    fireEvent.click(screen.getByRole("button", { name: /另一个任务/ }));
    await waitFor(() => expect(openEventStream).toHaveBeenCalledTimes(2));
    await act(async () => finish());
    expect(screen.queryByText("已取消等待")).toBeNull();
    expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
  });

  it("preserves the retry hint when the initial history read is rate limited", async () => {
    await openWorkspace({
      listMessages: vi.fn().mockRejectedValue(new ApiError(429, "RATE_LIMITED", "slow down", 17)),
    });
    expect(screen.getByRole("alert")).toHaveTextContent("17 秒");
  });
});
