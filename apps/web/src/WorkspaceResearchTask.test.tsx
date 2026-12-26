import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ApiClient, Session, User } from "@sextans/api-client";
import { Workspace } from "./components/Workspace";

beforeEach(() => {
  window.localStorage.clear();
});

const user: User = {
  id: "u1", tenant_id: "t1", username: "lin", display_name: "林工", role: "member",
};
const task: Session = {
  id: "task-1", tenant_id: "t1", user_id: "u1", kind: "research_task",
  stage: null, title: "低阻抗电解液研发", status: "active", depth: 0,
  read_only: false, history_completeness: "not_declared", parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", last_message_at: null,
};
const historical: Session = {
  ...task, id: "legacy-1", kind: "legacy_stage", stage: "molecule",
  title: "历史分子筛查", read_only: true,
};

function fakeApi(overrides: Partial<ApiClient> = {}): ApiClient {
  return {
    listSessions: vi.fn().mockResolvedValue([task, historical]),
    getSession: vi.fn().mockResolvedValue(task),
    listMessages: vi.fn().mockResolvedValue([]),
    listArtifacts: vi.fn().mockResolvedValue([]),
    createSession: vi.fn().mockResolvedValue({ ...task, id: "task-2", title: "新会话" }),
    openEventStream: vi.fn().mockReturnValue({ close: vi.fn() }),
    logout: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  } as unknown as ApiClient;
}

describe("Workspace research task and historical sessions", () => {
  it("restores durable waits even when no SSE events are available for replay", async () => {
    const waiting: Session = {
      ...task,
      run_state: "waiting",
      waiting_for: [{ operation_id: "operation-after-expiry" }],
    };
    const api = fakeApi({
      listSessions: vi.fn().mockResolvedValue([waiting]),
      getSession: vi.fn().mockResolvedValue(waiting),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByRole("heading", { name: "低阻抗电解液研发" });
    expect(screen.getByText("等待异步操作完成；您可以继续输入，结果到达后会自动恢复。")).toBeVisible();
    expect(api.openEventStream).toHaveBeenCalled();
  });

  it("creates a stage-free task without a stage switch or handoff entry", async () => {
    const api = fakeApi();
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByRole("heading", { name: "低阻抗电解液研发" });
    expect(screen.getByText("研发任务", { selector: ".stage-badge" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /交接/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /切换阶段|进入.*阶段/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "新建研发任务" }));
    await waitFor(() => expect(api.createSession).toHaveBeenCalledWith({}));
  });

  it("keeps the historical stage, lineage and handoff readable but disables writing", async () => {
    const api = fakeApi({
      getSession: vi.fn().mockImplementation((id: string) =>
        Promise.resolve(id === historical.id ? historical : task)),
      listHandoffs: vi.fn().mockResolvedValue({ handoffs: [], incoming: null }),
      getHandoffContext: vi.fn().mockResolvedValue({ handoff: null, artifacts: [] }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const pane = await screen.findByRole("complementary", { name: "会话脉络" });
    expect(within(pane).getByText(/历史阶段会话 · 分子筛查/)).toBeInTheDocument();
    fireEvent.click(within(pane).getByRole("button", { name: /历史分子筛查/ }));
    await screen.findByRole("heading", { name: "历史分子筛查" });
    expect(screen.getByText(/历史阶段会话 · 分子筛查/, { selector: ".stage-badge" })).toBeInTheDocument();
    expect(screen.getByPlaceholderText("历史阶段会话只读，可浏览消息、脉络、交接与产物")).toBeDisabled();
    expect(api.listHandoffs).toHaveBeenCalledWith(historical.id);
    expect(api.getHandoffContext).toHaveBeenCalledWith(historical.id);
    expect(screen.getByRole("button", { name: "发送" })).toBeDisabled();
  });
});

describe("Workspace teammate team view", () => {
  it("shows durable teammate status and cancels through the public API", async () => {
    const teammate = {
      id: "mate-1", research_task_id: task.id, actor_id: "teammate:mate-1",
      name: "独立调查员", task: "形成独立结论", status: "executing" as const,
      tools: [], context_refs: [], result: null, error: null, run_id: "run-mate",
      raw_record_refs: [], created_at: task.created_at, updated_at: task.updated_at,
    };
    const cancelTeammate = vi.fn().mockResolvedValue({ ...teammate, status: "cancelled" });
    const api = fakeApi({
      listTeammates: vi.fn().mockResolvedValue([teammate]),
      cancelTeammate,
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const pane = await screen.findByRole("region", { name: "协作者团队" });
    expect(within(pane).getByText("独立调查员")).toBeInTheDocument();
    expect(within(pane).getByText("执行中")).toBeInTheDocument();
    fireEvent.click(within(pane).getByRole("button", { name: "取消协作者" }));
    await waitFor(() => expect(cancelTeammate).toHaveBeenCalledWith(task.id, teammate.id));
    expect(within(pane).getByText("已取消")).toBeInTheDocument();
  });
});
