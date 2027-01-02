import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
  title: "低阻抗电解液研发", status: "active", depth: 0,
  read_only: false, history_completeness: "not_declared", parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", last_message_at: null,
};

function fakeApi(overrides: Partial<ApiClient> = {}): ApiClient {
  return {
    listSessions: vi.fn().mockResolvedValue([task]),
    getSession: vi.fn().mockResolvedValue(task),
    listMessages: vi.fn().mockResolvedValue([]),
    listArtifacts: vi.fn().mockResolvedValue([]),
    createSession: vi.fn().mockResolvedValue({ ...task, id: "task-2", title: "新会话" }),
    openEventStream: vi.fn().mockReturnValue({ close: vi.fn() }),
    logout: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  } as unknown as ApiClient;
}

describe("Workspace research tasks", () => {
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
    expect(screen.getByText("等待异步操作完成，可继续输入。")).toBeVisible();
    expect(api.openEventStream).toHaveBeenCalled();
  });

  it("creates a task without a stage switch or handoff entry", async () => {
    const api = fakeApi();
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByRole("heading", { name: "低阻抗电解液研发" });
    expect(screen.getByText("研发任务", { selector: ".stage-badge" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /交接/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /切换阶段|进入.*阶段/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "新建研发任务" }));
    await waitFor(() => expect(api.createSession).toHaveBeenCalledWith({}));
  });

  it("loads a research task without requesting or rendering handoff data", async () => {
    const listHandoffs = vi.fn().mockResolvedValue({ handoffs: [], incoming: null });
    const getHandoffContext = vi.fn().mockResolvedValue({ handoff: null, artifacts: [] });
    const api = fakeApi({
      listHandoffs,
      getHandoffContext,
    } as unknown as Partial<ApiClient>);
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByRole("heading", { name: "低阻抗电解液研发" });
    expect(listHandoffs).not.toHaveBeenCalled();
    expect(getHandoffContext).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /交接/ })).not.toBeInTheDocument();
    expect(screen.queryByText("交接记录")).not.toBeInTheDocument();
    const context = screen.getByRole("complementary", { name: "上下文面板" });
    expect(within(context).getByText("记忆卡片")).toBeInTheDocument();
    expect(within(context).getByText("已启用能力")).toBeInTheDocument();
    expect(within(context).queryByText("交接记录")).not.toBeInTheDocument();
  });

  it("does not show a downstream initialization banner or handoff retry for a failed session", async () => {
    const failed: Session = { ...task, status: "initializing_failed", read_only: true };
    const api = fakeApi({
      listSessions: vi.fn().mockResolvedValue([failed]),
      getSession: vi.fn().mockResolvedValue(failed),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByRole("heading", { name: "低阻抗电解液研发" });
    expect(screen.queryByText(/下游会话初始化失败/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重试初始化" })).not.toBeInTheDocument();
  });

  it("does not show a downstream initialization note for a non-active session", async () => {
    const initializing: Session = { ...task, status: "initializing", read_only: true };
    const api = fakeApi({
      listSessions: vi.fn().mockResolvedValue([initializing]),
      getSession: vi.fn().mockResolvedValue(initializing),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByRole("heading", { name: "低阻抗电解液研发" });
    expect(screen.queryByText(/正在初始化下游会话/)).not.toBeInTheDocument();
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

describe("Workspace goals", () => {
  it("explains missing usage and lets the owner cancel and start over", async () => {
    const goal = {
      id: "g", objective: "寻找候选", status: "paused", budget: 100, usage_unresolved: true,
      notice: "追加额度无法恢复。若服务商始终未返回用量，请取消目标后重新设置。",
    };
    const api = fakeApi({
      listGoals: vi.fn().mockResolvedValue([goal]),
      cancelGoal: vi.fn().mockResolvedValue({ ...goal, status: "cancelled", notice: "" }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    expect(await screen.findByText(goal.notice)).toBeVisible();
    expect(screen.queryByText("恢复目标")).toBeNull();
    expect(screen.queryByText("追加额度")).toBeNull();
    fireEvent.click(screen.getByText("取消目标"));
    expect(await screen.findByText("设置自主目标")).toBeVisible();
  });

  it("shows team overage and requires a separate resume after raising the limit", async () => {
    const goal = {
      id: "g", objective: "寻找候选", status: "paused", used: 125, budget: 100,
    };
    const api = fakeApi({
      listGoals: vi.fn().mockResolvedValueOnce([{ ...goal, status: "waiting", used: 20 }])
        .mockResolvedValueOnce([goal]).mockResolvedValue([{ ...goal, budget: 150 }]),
      raiseGoalBudget: vi.fn().mockResolvedValue({ ...goal, budget: 150 }),
      resumeGoal: vi.fn().mockResolvedValue({ ...goal, budget: 150, status: "running" }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    expect(await screen.findByText(/20 \/ 100 Token/)).toBeVisible();
    await waitFor(() => expect(api.openEventStream).toHaveBeenCalled());
    const emit = vi.mocked(api.openEventStream).mock.calls[0][1];
    act(() => {
      for (let i = 0; i < 2; i++) emit({
        id: "goal-change", type: "goal.changed", session_id: task.id, schema_version: "1",
        created_at: task.created_at,
        data: { goal_id: goal.id, message_id: "pause", seq: 1,
          content: [{ type: "text", text: "自主目标已暂停。" }] },
      });
    });
    expect(await screen.findByText(/超出 25 Token/)).toBeVisible();
    expect(screen.getAllByText("自主目标已暂停。")).toHaveLength(1);
    expect(screen.getByText("恢复目标")).toBeDisabled();
    fireEvent.change(screen.getByLabelText("新总额度"), { target: { value: "150" } });
    fireEvent.click(screen.getByText("追加额度"));
    expect(await screen.findByText(/125 \/ 150 Token/)).toBeVisible();
    expect(screen.getByText("恢复目标")).toBeEnabled();
    expect(api.resumeGoal).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("恢复目标"));
    expect(api.resumeGoal).toHaveBeenCalledWith(task.id, goal.id, undefined);
  });

  it("restores merged progress, blockers and completion evidence", async () => {
    const api = fakeApi({ listGoals: vi.fn().mockResolvedValue([
      { id: "g2", objective: "整理样品", status: "blocked", progress: ["找到三种样品"],
        report: { partial_results: "部分数据", attempts: "重复测量", missing: "缺少对照组" } },
      { id: "g1", objective: "筛查", status: "completed",
        report: { summary: "检索结束", requirements: [{ requirement: "比较", satisfied: true,
          evidence: "文献支持", limitations: "仅供定性分析" }] } },
    ]) });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    expect(await screen.findByText("找到三种样品")).toBeVisible();
    expect(screen.getByText(/缺少对照组/)).toBeVisible();
    fireEvent.click(screen.getByText(/历史目标/));
    expect(screen.getByText("检索结束")).toBeVisible();
    expect(screen.getByText(/文献支持/)).toBeVisible();
    expect(screen.getByText(/仅供定性分析/)).toBeVisible();
  });

  it("preserves the draft when entering goal mode and keeps viewers read-only", async () => {
    const api = fakeApi({ listGoals: vi.fn().mockResolvedValueOnce([]).mockResolvedValue([{
      id: "goal-1", objective: "检索论文", revision: 1, status: "waiting",
      waiting_for: ["协作者 文献调查员", "计算 op"],
      created_at: task.created_at, updated_at: task.updated_at,
    }]) });
    const first = render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const setup = await screen.findByRole("button", { name: "设置自主目标" });
    const input = screen.getByLabelText("研发目标");
    fireEvent.change(input, { target: { value: "比较电解液" } });
    fireEvent.click(setup);
    expect(input).toHaveValue("/goal 比较电解液");
    expect(input).toHaveFocus();
    first.unmount();
    render(<Workspace api={api} user={{ ...user, role: "viewer" }} onLogout={vi.fn()} />);
    expect(await screen.findByText("检索论文")).toBeVisible();
    expect(screen.getByText("等待：协作者 文献调查员、计算 op")).toBeVisible();
    expect(screen.queryByRole("button", { name: "取消目标" })).toBeNull();
    expect(screen.queryByRole("button", { name: "设置自主目标" })).toBeNull();
  });

  it("sets a goal from the composer, restores it and keeps cancellation history", async () => {
    const goal = {
      id: "goal-1", objective: "寻找五个候选", revision: 1, status: "running",
      created_at: task.created_at, updated_at: task.updated_at,
    };
    const api = fakeApi({
      listGoals: vi.fn().mockResolvedValueOnce([]).mockResolvedValue([goal]),
      createGoal: vi.fn().mockResolvedValue(goal),
      cancelGoal: vi.fn().mockResolvedValue({ ...goal, status: "cancelled" }),
      sendMessage: vi.fn(),
    });
    const workspace = <Workspace api={api} user={user} onLogout={vi.fn()} />;
    const first = render(workspace);
    await screen.findByRole("button", { name: "设置自主目标" });
    fireEvent.change(screen.getByLabelText("研发目标"), { target: { value: "/goal 寻找五个候选" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    expect(await screen.findByText(goal.objective)).toBeVisible();
    expect(api.createGoal).toHaveBeenCalledWith(task.id, goal.objective, expect.any(String));
    expect(api.sendMessage).not.toHaveBeenCalled();
    first.unmount();
    render(workspace);
    expect(await screen.findByText(goal.objective)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "取消目标" }));
    await screen.findByRole("button", { name: "设置自主目标" });
    expect(api.cancelGoal).toHaveBeenCalledWith(task.id, goal.id);
    fireEvent.click(screen.getByText(/历史目标/));
    expect(screen.getByText("已取消")).toBeVisible();
    expect(screen.getByText(goal.objective)).toBeVisible();
  });

  it("pauses by command and resumes by button, requiring missing data after a block", async () => {
    const goal = {
      id: "goal-1", objective: "寻找五个候选", revision: 1, status: "running",
      created_at: task.created_at, updated_at: task.updated_at,
    };
    const api = fakeApi({
      listGoals: vi.fn().mockResolvedValueOnce([goal]).mockResolvedValue([{
        ...goal, status: "blocked",
        report: { partial_results: "三个候选", attempts: "查阅记录", missing: "样本" },
      }]),
      pauseGoal: vi.fn().mockResolvedValue({ ...goal, status: "paused" }),
      resumeGoal: vi.fn().mockResolvedValue(goal),
    });
    const workspace = <Workspace api={api} user={user} onLogout={vi.fn()} />;
    const first = render(workspace);
    await screen.findByRole("button", { name: "暂停目标" });
    fireEvent.change(screen.getByLabelText("研发目标"), { target: { value: "/goal pause" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    fireEvent.click(await screen.findByRole("button", { name: "恢复目标" }));
    await screen.findByRole("button", { name: "暂停目标" });
    expect(api.pauseGoal).toHaveBeenCalledWith(task.id, goal.id);
    first.unmount();
    render(workspace);
    expect(await screen.findByText("部分成果：三个候选")).toBeVisible();
    expect(screen.getByText("已尝试：查阅记录")).toBeVisible();
    expect(screen.getByText("仍需：样本")).toBeVisible();
    const resume = screen.getByRole("button", { name: "恢复目标" });
    expect(resume).toBeDisabled();
    fireEvent.change(screen.getByLabelText("补充条件"), { target: { value: "样本 A" } });
    fireEvent.click(resume);
    await screen.findByRole("button", { name: "暂停目标" });
    expect(api.resumeGoal).toHaveBeenLastCalledWith(task.id, goal.id, "样本 A");
  });
});

it("shows the goal reply and restores earlier revisions without resuming a paused goal", async () => {
  const updated = {
    id: "g", objective: "寻找七个候选", previous_objectives: ["寻找五个候选"],
    revision: 2, status: "paused", created_at: task.created_at, updated_at: task.updated_at,
  };
  const text = "把自主目标改为：寻找七个候选";
  const message = {
    id: "m", role: "user", seq: 1, session_id: task.id, created_at: task.created_at,
    content: [{ type: "text", text }], artifact_refs: [], skill_activations: [],
  };
  const api = fakeApi({
    listGoals: vi.fn().mockResolvedValueOnce([{ ...updated, objective: "寻找五个候选",
      previous_objectives: [], revision: 1 }]).mockResolvedValue([updated]),
    sendMessage: vi.fn().mockResolvedValue({
      message, run_id: "queued", goal_reply: { ...message, id: "reply", seq: 2,
        role: "assistant", content: [{ type: "text", text: "已更新目标" }] },
    }),
  });
  const workspace = <Workspace api={api} user={user} onLogout={vi.fn()} />;
  const first = render(workspace);
  await screen.findByText("寻找五个候选");
  fireEvent.change(screen.getByLabelText("研发目标"), { target: { value: text } });
  fireEvent.click(screen.getByRole("button", { name: "发送" }));
  expect(await screen.findByText("已更新目标")).toBeVisible();
  expect(await screen.findByText("寻找七个候选")).toBeVisible();
  first.unmount();
  render(workspace);
  fireEvent.click(await screen.findByText(/修订记录/));
  expect(screen.getByText(/第 1 版.*寻找五个候选/)).toBeVisible();
  expect(screen.getByRole("button", { name: "恢复目标" })).toBeVisible();
});

it("shows the remaining retry seconds and attempt while the goal backs off", async () => {
  const goal = { id: "g-backoff", objective: "检索论文", revision: 1, status: "running",
    notice: "运行失败（TIMEOUT），60 秒后第 1 次重试。",
    retry_in_seconds: 42, retry_attempt: 1 };
  const api = fakeApi({ listGoals: vi.fn().mockResolvedValue([goal]) });
  render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
  expect(await screen.findByText(/第 1 次重试 · 剩余 42 秒/)).toBeVisible();
});

it("restores the reason for an automatic pause and allows explicit resume", async () => {
  const goal = { id: "g", objective: "检索论文", revision: 1, status: "paused",
    notice: "连续 5 轮没有新证据或结论，目标已暂停。请调整策略后恢复。" };
  const api = fakeApi({
    listGoals: vi.fn().mockResolvedValue([goal]),
    resumeGoal: vi.fn().mockResolvedValue({ ...goal, status: "running", notice: "" }),
  });
  render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
  expect(await screen.findByText(goal.notice)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "恢复目标" }));
  await screen.findByRole("button", { name: "暂停目标" });
  expect(screen.queryByText(goal.notice)).toBeNull();
});

it("restores a single completed goal and its evidence after an offline continuation", async () => {
  const goal = {
    id: "g", objective: "寻找五个候选", revision: 1, status: "running",
    progress: ["已找到 A、B、C"], updated_at: "2026-12-31T10:00:00Z",
  };
  const api = fakeApi({
    listGoals: vi.fn().mockResolvedValueOnce([goal]).mockResolvedValue([{
      ...goal, status: "completed",
      report: { summary: "五个候选已齐", requirements: [{
        requirement: "五个候选", satisfied: true, evidence: "A、B、C、D、E", limitations: "尚未实验验证",
      }] },
    }]),
  });
  const workspace = <Workspace api={api} user={user} onLogout={vi.fn()} />;
  const first = render(workspace);
  expect(await screen.findByText(goal.progress[0])).toBeVisible();
  first.unmount();
  render(workspace);
  fireEvent.click(await screen.findByText("历史目标（1）"));
  expect(screen.getByText("五个候选已齐")).toBeVisible();
  expect(screen.getByText("依据：A、B、C、D、E")).toBeVisible();
  expect(screen.queryByRole("button", { name: "恢复目标" })).toBeNull();
});
