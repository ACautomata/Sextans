import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Session, User } from "@sextans/api-client";
import { LineagePane } from "./LineagePane";
import { TopBar } from "./TopBar";

const member: User = {
  id: "u1", tenant_id: "t1", username: "lin", display_name: "林工", role: "member",
};
const viewer: User = { ...member, id: "u2", username: "guest", display_name: "访客", role: "viewer" };
const admin: User = { ...member, id: "u3", username: "admin", display_name: "管理账号", role: "admin" };

function session(overrides: Partial<Session> = {}): Session {
  return {
    id: "task-1", tenant_id: "t1", user_id: "u1", kind: "research_task",
    title: "电解液研发", status: "active", depth: 0, parent_session_id: null,
    created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", last_message_at: null,
    ...overrides,
  };
}

describe("LineagePane task grouping", () => {
  it("lists research tasks and their downstream tasks in one group without stage labels", () => {
    const task = session();
    const child = session({
      id: "task-2", parent_session_id: "task-1", depth: 1,
      title: "电解液研发 · 配方设计", read_only: true,
    });
    render(
      <LineagePane
        sessions={[task, child]}
        activeId="task-1"
        onSelect={vi.fn()}
        onCreate={vi.fn()}
        onLogout={vi.fn()}
      />,
    );
    const pane = screen.getByRole("complementary", { name: "会话脉络" });
    const research = within(pane).getByRole("region", { name: "研发任务与会话" });
    expect(within(research).getByRole("heading", { name: "研发任务" })).toBeInTheDocument();
    expect(within(research).getByText("电解液研发")).toBeInTheDocument();
    expect(within(research).getByText("电解液研发：配方设计")).toBeInTheDocument();
    expect(within(research).getByText("只读")).toBeInTheDocument();
    expect(within(pane).queryByRole("region", { name: /历史阶段/ })).not.toBeInTheDocument();
    expect(within(pane).queryByText("分子筛查")).not.toBeInTheDocument();
    expect(within(pane).queryByText("配方筛查")).not.toBeInTheDocument();
    expect(within(pane).queryByText("实验材料编写")).not.toBeInTheDocument();
    const dots = pane.querySelectorAll(".lineage-dot");
    expect(dots).toHaveLength(2);
    dots.forEach((dot) => expect(dot).not.toHaveAttribute("style"));
  });

  it("marks forks and read-only tasks", () => {
    const root = session({ read_only: true });
    const forkA = session({ id: "task-2", parent_session_id: "task-1", depth: 1 });
    const forkB = session({
      id: "task-3", parent_session_id: "task-1", depth: 1, title: "另一条路线",
      status: "archived",
    });
    render(
      <LineagePane
        sessions={[root, forkA, forkB]}
        activeId="task-1"
        onSelect={vi.fn()}
        onCreate={vi.fn()}
        onLogout={vi.fn()}
      />,
    );
    const pane = screen.getByRole("complementary", { name: "会话脉络" });
    expect(within(pane).getByText("分叉")).toBeInTheDocument();
    expect(within(pane).getByText("只读")).toBeInTheDocument();
    expect(within(pane).getByText(/已归档/)).toBeInTheDocument();
  });

  it("hides the create action for viewers", () => {
    render(
      <LineagePane
        sessions={[session()]}
        activeId="task-1"
        onSelect={vi.fn()}
        onCreate={vi.fn()}
        onLogout={vi.fn()}
        canCreate={false}
      />,
    );
    expect(screen.queryByRole("button", { name: "新建研发任务" })).not.toBeInTheDocument();
  });
});

describe("TopBar role-aware controls", () => {
  it("shows the role and disables writes for viewers", () => {
    const onToggle = vi.fn();
    render(<TopBar session={session()} user={viewer} onToggleReviewMode={onToggle} />);
    expect(screen.getByText("查看者", { selector: ".role-badge" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /交接|阶段/ })).not.toBeInTheDocument();
    expect(screen.getByText("只读")).toBeInTheDocument();
    const toggle = screen.getByRole("button", { name: "切换为手动审核" });
    expect(toggle).toBeDisabled();
    expect(toggle).toHaveAttribute("title", "查看者只读，可浏览任务与证据");
  });

  it("keeps administrators read-only on tasks owned by another member", () => {
    const onToggle = vi.fn();
    render(<TopBar session={session({ user_id: "other" })} user={admin} onToggleReviewMode={onToggle} />);
    expect(screen.getByText("管理员", { selector: ".role-badge" })).toBeInTheDocument();
    expect(screen.getByText("只读")).toBeInTheDocument();
    const toggle = screen.getByRole("button", { name: "切换为手动审核" });
    expect(toggle).toBeDisabled();
    expect(toggle).toHaveAttribute("title", "仅任务所有者可操作，管理员只读查看");
    fireEvent.click(toggle);
    expect(onToggle).not.toHaveBeenCalled();
  });

  it("names the review toggle by the action it performs", () => {
    const onToggle = vi.fn();
    render(
      <TopBar
        session={session({ review_mode: "manual" })}
        user={member}
        onToggleReviewMode={onToggle}
      />,
    );
    const toggle = screen.getByRole("button", { name: "切换为自动审核" });
    expect(toggle).toHaveAttribute("title", "切换为自动审核");
    fireEvent.click(toggle);
    expect(onToggle).toHaveBeenCalledOnce();
  });
});
