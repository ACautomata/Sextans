import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError, type TeamBoard, type Teammate } from "@sextans/api-client";
import { TeamPanel } from "./components/TeamPanel";

const teammate: Teammate = {
  id: "tm1", research_task_id: "task", actor_id: "teammate:tm1", name: "调查员甲",
  task: "调查", tools: [], context_refs: [], raw_record_refs: [], status: "executing",
  result: null, error: null, run_id: "run1", created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
};
const board: TeamBoard = {
  tasks: [{
    id: "board1", research_task_id: "task", parent_task_id: null, title: "依赖调查",
    detail: "等待前置完成", creator_actor_id: "main", assignee_actor_id: "teammate:tm1",
    status: "blocked", dependencies: ["pre"], result: null, blocked_reason: "前置失败",
    error: null, record_refs: [], version: 3, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
  }],
  messages: [{
    id: "message1", research_task_id: "task", task_id: "board1", sender_actor_id: "teammate:tm2",
    recipient_actor_id: "teammate:tm1", content: "直接依据", causal_id: "cause", correlation_id: "board1",
    record_refs: [], created_at: "2026-01-01T00:00:00Z",
  }],
};

describe("TeamPanel collaboration observation", () => {
  it("shows board state and directed messages without offering task ownership", () => {
    render(<TeamPanel teammates={[teammate]} board={board} onCancel={vi.fn()} readOnly />);
    expect(screen.getByText("依赖调查")).toBeInTheDocument();
    expect(screen.getByText("前置失败")).toBeInTheDocument();
    expect(screen.getByText(/teammate:tm2 发给 teammate:tm1：直接依据/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "取消协作者" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("请求主助手调整任务")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /领取|推进/ })).not.toBeInTheDocument();
  });

  it("requests a main-assistant adjustment rather than advancing a task", async () => {
    const adjust = vi.fn().mockResolvedValue(undefined);
    render(<TeamPanel teammates={[teammate]} board={board} onCancel={vi.fn()} onRequestAdjustment={adjust} />);
    fireEvent.change(screen.getByLabelText("请求主助手调整任务"), { target: { value: "请重分配阻塞任务" } });
    fireEvent.click(screen.getByRole("button", { name: "请求调整" }));
    await waitFor(() => expect(adjust).toHaveBeenCalledWith("请重分配阻塞任务"));
  });
});

describe("TeamPanel ownership, adjustment drafts and failures", () => {
  it("shows Chinese task state, ownership and dependencies but no human claim or advance action", () => {
    render(<TeamPanel teammates={[teammate]} board={board} onCancel={vi.fn()} />);
    const panel = screen.getByRole("region", { name: "协作者团队" });
    expect(within(panel).getByText("受阻")).toBeInTheDocument();
    expect(within(panel).getByText(/创建者：主助手/)).toBeInTheDocument();
    expect(within(panel).getByText(/负责：teammate:tm1/)).toBeInTheDocument();
    expect(within(panel).getByText(/依赖：pre/)).toBeInTheDocument();
    expect(within(panel).queryByRole("button", { name: /领取|推进|认领/ })).not.toBeInTheDocument();
  });

  it("offers a task target selector and sends the observed task version", async () => {
    const adjust = vi.fn().mockResolvedValue(undefined);
    render(
      <TeamPanel
        teammates={[teammate]}
        board={{ ...board, tasks: [...board.tasks, { ...board.tasks[0], id: "board2", title: "补充检索", status: "ready", version: 5 }] }}
        onCancel={vi.fn()}
        onRequestAdjustment={adjust}
      />,
    );
    fireEvent.change(screen.getByLabelText("调整目标"), { target: { value: "board2" } });
    fireEvent.change(screen.getByLabelText("请求主助手调整任务"), { target: { value: "改为先检索" } });
    fireEvent.click(screen.getByRole("button", { name: "请求调整" }));
    await waitFor(() => expect(adjust).toHaveBeenCalledWith("改为先检索", "board2", 5));
  });

  it("keeps the adjustment draft and shows a version conflict message", async () => {
    const adjust = vi
      .fn()
      .mockRejectedValue(new ApiError(409, "CONFLICT", "task version conflict"));
    render(<TeamPanel teammates={[teammate]} board={board} onCancel={vi.fn()} onRequestAdjustment={adjust} />);
    fireEvent.change(screen.getByLabelText("调整目标"), { target: { value: "board1" } });
    fireEvent.change(screen.getByLabelText("请求主助手调整任务"), { target: { value: "请重新分配" } });
    fireEvent.click(screen.getByRole("button", { name: "请求调整" }));
    expect(await screen.findByText(/任务版本已变化/)).toBeInTheDocument();
    expect(screen.getByLabelText("请求主助手调整任务")).toHaveValue("请重新分配");
    expect(adjust).toHaveBeenCalledWith("请重新分配", "board1", 3);
  });

  it("hides sections without data instead of showing empty states", () => {
    const { container, rerender } = render(
      <TeamPanel
        teammates={[]}
        board={{ tasks: [], messages: [] }}
        onCancel={vi.fn()}
        readOnly
      />,
    );
    expect(container).toBeEmptyDOMElement();

    rerender(
      <TeamPanel
        teammates={[teammate]}
        board={{ tasks: [], messages: [] }}
        onCancel={vi.fn()}
        readOnly
      />,
    );
    expect(screen.getByText("调查员甲")).toBeInTheDocument();
    expect(screen.queryByText("暂无协作者")).not.toBeInTheDocument();
    expect(screen.queryByText("任务看板")).not.toBeInTheDocument();
    expect(screen.queryByText("定向消息")).not.toBeInTheDocument();
  });

  it("shows a cancellation error without hiding the collaborator", async () => {
    const onCancel = vi.fn().mockRejectedValue(new ApiError(409, "CONFLICT", "teammate already finished"));
    render(<TeamPanel teammates={[teammate]} board={board} onCancel={onCancel} />);
    fireEvent.click(screen.getByRole("button", { name: "取消协作者" }));
    expect(await screen.findByText(/取消协作者失败/)).toBeInTheDocument();
    expect(screen.getByText("调查员甲")).toBeInTheDocument();
  });
});
