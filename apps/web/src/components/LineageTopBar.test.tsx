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
    id: "task-1", tenant_id: "t1", user_id: "u1", kind: "research_task", stage: null,
    title: "电解液研发", status: "active", depth: 0, parent_session_id: null,
    created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", last_message_at: null,
    ...overrides,
  };
}

describe("LineagePane task grouping", () => {
  it("separates research tasks from historical stage sessions", () => {
    const task = session();
    const legacy = session({
      id: "legacy-1", kind: "legacy_stage", stage: "molecule", title: "历史分子筛查",
      read_only: true, parent_session_id: "task-1", depth: 1,
    });
    render(
      <LineagePane
        sessions={[task, legacy]}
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
    const history = within(pane).getByRole("region", { name: "历史阶段会话（只读）" });
    expect(within(history).getByText("历史分子筛查")).toBeInTheDocument();
    expect(within(history).getByText("分子筛查")).toBeInTheDocument();
    expect(within(research).queryByText("历史分子筛查")).not.toBeInTheDocument();
  });

  it("renders stage as text, keeps the lineage dot neutral and normalizes title separators", () => {
    const legacy = session({
      id: "legacy-1", kind: "legacy_stage", stage: "molecule",
      title: "历史分子筛查 · 配方筛查", read_only: true, parent_session_id: "task-1", depth: 1,
    });
    render(
      <LineagePane
        sessions={[session(), legacy]}
        activeId="task-1"
        onSelect={vi.fn()}
        onCreate={vi.fn()}
        onLogout={vi.fn()}
      />,
    );
    const pane = screen.getByRole("complementary", { name: "会话脉络" });
    expect(within(pane).getByText("历史分子筛查：配方筛查")).toBeInTheDocument();
    expect(within(pane).getByText("分子筛查")).toBeInTheDocument();
    const dots = pane.querySelectorAll(".lineage-dot");
    expect(dots).toHaveLength(2);
    dots.forEach((dot) => expect(dot).not.toHaveAttribute("style"));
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
