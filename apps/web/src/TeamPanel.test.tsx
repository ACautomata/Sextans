import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { TeamBoard, Teammate } from "@sextans/api-client";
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
    expect(screen.getByText("blocked · v3")).toBeInTheDocument();
    expect(screen.getByText("前置失败")).toBeInTheDocument();
    expect(screen.getByText(/teammate:tm2 → teammate:tm1：直接依据/)).toBeInTheDocument();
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
