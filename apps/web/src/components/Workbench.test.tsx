import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Message, Session, User } from "@sextans/api-client";
import { Composer } from "./Composer";
import { ContextPanel } from "./ContextPanel";
import { LineagePane } from "./LineagePane";
import { TopBar } from "./TopBar";

const user: User = {
  id: "u1",
  tenant_id: "t1",
  username: "lin",
  display_name: "林工",
  role: "member",
};

function session(overrides: Partial<Session>): Session {
  return {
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
    ...overrides,
  };
}

function message(overrides: Partial<Message>): Message {
  return {
    id: "m1",
    session_id: "s1",
    seq: 1,
    role: "assistant",
    content: [{ type: "text", text: "内容" }],
    artifact_refs: [],
    skill_activations: [],
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

describe("TopBar", () => {
  it("shows wordmark, stage badge, session title, handoff button and user", () => {
    render(<TopBar session={session({})} user={user} />);
    expect(screen.getByText("LISHEN")).toBeInTheDocument();
    expect(screen.getByText("电池化工智能工作台")).toBeInTheDocument();
    expect(screen.getByText("研发任务")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "高镍三元电解液添加剂筛查" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /交接/ })).not.toBeInTheDocument();
    expect(screen.getByText("林工")).toBeInTheDocument();
  });

  it("never offers a handoff for historical or archived sessions", () => {
    const { rerender } = render(
      <TopBar session={session({ kind: "legacy_stage", stage: "material", depth: 2 })} user={user} />,
    );
    expect(screen.queryByRole("button", { name: /交接/ })).not.toBeInTheDocument();

    rerender(<TopBar session={session({ status: "archived" })} user={user} />);
    expect(screen.queryByRole("button", { name: /交接/ })).not.toBeInTheDocument();
  });

  it("disables the review mode toggle for read-only sessions", () => {
    const onToggleReviewMode = vi.fn();
    const { rerender } = render(
      <TopBar
        session={session({})}
        user={user}
        onToggleReviewMode={onToggleReviewMode}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "切换为手动审核" }));
    expect(onToggleReviewMode).toHaveBeenCalledOnce();

    rerender(
      <TopBar
        session={session({ read_only: true })}
        user={user}
        onToggleReviewMode={onToggleReviewMode}
      />,
    );
    expect(screen.getByRole("button", { name: "切换为手动审核" })).toBeDisabled();
  });

  it("shows the username when no display name is set", () => {
    render(<TopBar session={null} user={{ ...user, display_name: null }} />);
    expect(screen.getByText("lin")).toBeInTheDocument();
    expect(screen.getByText("未选择会话")).toBeInTheDocument();
  });
});

describe("LineagePane", () => {
  const root = session({ id: "s1" });
  const child = session({
    id: "s2",
    parent_session_id: "s1",
    stage: "formulation",
    depth: 1,
    title: "NCM811 电解液配方筛查（PS 路线）",
  });
  const archived = session({
    id: "s3",
    parent_session_id: "s1",
    stage: "formulation",
    depth: 1,
    title: "NCM811 电解液配方筛查（DTD 路线）",
    status: "archived",
  });

  it("renders the session lineage tree with parent/downstream relations", () => {
    const onSelect = vi.fn();
    render(
      <LineagePane
        sessions={[root, child, archived]}
        activeId="s1"
        onSelect={onSelect}
        onCreate={vi.fn()}
        onLogout={vi.fn()}
      />,
    );
    const pane = screen.getByRole("complementary", { name: "会话脉络" });
    expect(within(pane).getByText("会话脉络")).toBeInTheDocument();
    expect(within(pane).getByText("高镍三元电解液添加剂筛查")).toBeInTheDocument();
    expect(within(pane).getByText("NCM811 电解液配方筛查（PS 路线）")).toBeInTheDocument();
    expect(within(pane).getByText("NCM811 电解液配方筛查（DTD 路线）")).toBeInTheDocument();
    expect(within(pane).getAllByText("下游会话")).toHaveLength(2);
    expect(within(pane).getByText("当前会话")).toBeInTheDocument();
    expect(within(pane).getByText(/已归档/)).toBeInTheDocument();

    fireEvent.click(within(pane).getByRole("button", { name: /NCM811 电解液配方筛查（PS 路线）/ }));
    expect(onSelect).toHaveBeenCalledWith("s2");
  });

  it("marks the parent as 上级会话 when a downstream session is active", () => {
    render(
      <LineagePane
        sessions={[root, child]}
        activeId="s2"
        onSelect={vi.fn()}
        onCreate={vi.fn()}
        onLogout={vi.fn()}
      />,
    );
    expect(screen.getByText("上级会话")).toBeInTheDocument();
    expect(screen.getByText("当前会话")).toBeInTheDocument();
  });

  it("offers new session and logout actions", () => {
    const onCreate = vi.fn();
    const onLogout = vi.fn();
    render(
      <LineagePane
        sessions={[]}
        activeId={null}
        onSelect={vi.fn()}
        onCreate={onCreate}
        onLogout={onLogout}
      />,
    );
    expect(screen.getByText("暂无研发任务")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "新建研发任务" }));
    fireEvent.click(screen.getByRole("button", { name: "退出登录" }));
    expect(onCreate).toHaveBeenCalledOnce();
    expect(onLogout).toHaveBeenCalledOnce();
  });
});

describe("ContextPanel", () => {
  const root = session({ id: "s1" });
  const child = session({
    id: "s2",
    parent_session_id: "s1",
    stage: "formulation",
    depth: 1,
    title: "NCM811 电解液配方筛查（PS 路线）",
  });

  it("shows enabled capabilities, artifacts and handoff records from available data", () => {
    render(
      <ContextPanel
        session={root}
        sessions={[root, child]}
        messages={[
          message({
            id: "m1",
            skill_activations: ["molecule-screening", "literature-evidence"],
            artifact_refs: ["art-1"],
          }),
        ]}
      />,
    );
    const pane = screen.getByRole("complementary", { name: "上下文面板" });
    expect(within(pane).getByText("上下文面板")).toBeInTheDocument();
    expect(within(pane).getByText("已启用能力")).toBeInTheDocument();
    expect(within(pane).getByText("分子筛查")).toBeInTheDocument();
    expect(within(pane).getByText("文献检索")).toBeInTheDocument();
    expect(within(pane).getByText("产物")).toBeInTheDocument();
    expect(within(pane).getByText("产物 1")).toBeInTheDocument();
    expect(within(pane).getByText("交接记录")).toBeInTheDocument();
    expect(within(pane).getByText("下游会话「NCM811 电解液配方筛查（PS 路线）」")).toBeInTheDocument();
  });

  it("shows empty states when there is no data", () => {
    render(<ContextPanel session={root} sessions={[root]} messages={[]} />);
    expect(screen.getByText("暂无已启用能力")).toBeInTheDocument();
    expect(screen.getByText("暂无产物")).toBeInTheDocument();
    expect(screen.getByText("暂无交接记录")).toBeInTheDocument();
  });

  it("shows the parent session in handoff records for a downstream session", () => {
    render(<ContextPanel session={child} sessions={[root, child]} messages={[]} />);
    expect(screen.getByText("来自上级会话「高镍三元电解液添加剂筛查」")).toBeInTheDocument();
  });
});

describe("Composer run controls", () => {
  it("disables input and offers stop while a run is active", () => {
    const onStop = vi.fn();
    render(<Composer value="" onChange={vi.fn()} onSubmit={vi.fn()} onStop={onStop} running />);
    expect(screen.getByPlaceholderText("助手正在处理…")).toBeDisabled();
    expect(screen.getByRole("button", { name: "发送" })).toBeDisabled();
    expect(screen.queryByText(/助手处理中 · 可随时停止/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "停止" }));
    expect(onStop).toHaveBeenCalledOnce();
  });

  it("waits for confirmation while interrupted and hides stop", () => {
    render(<Composer value="" onChange={vi.fn()} onSubmit={vi.fn()} interrupted />);
    expect(screen.getByPlaceholderText("等待您确认后继续…")).toBeDisabled();
    expect(screen.queryByRole("button", { name: "停止" })).not.toBeInTheDocument();
  });

  it("does not submit on Enter while an IME composition is active", () => {
    const onSubmit = vi.fn();
    render(<Composer value="筛选" onChange={vi.fn()} onSubmit={onSubmit} />);
    const input = screen.getByPlaceholderText("描述你的研发目标…");

    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
    expect(onSubmit).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Enter" });
    expect(onSubmit).toHaveBeenCalledOnce();
  });
});

describe("raw archive status", () => {
  it("distinguishes a trimmed prompt from complete permanent raw records", async () => {
    const { archiveStatusLabel } = await import("../domain");
    expect(
      archiveStatusLabel({
        record_count: 8,
        archive: "complete",
        prompt_trimmed: true,
        raw_missing: false,
        last_sequence: 8,
        anomaly_count: 0,
      }),
    ).toEqual({
      prompt: "上下文已裁剪，完整原始记录仍保留",
      archive: "原始档案完整（8 条）",
      tone: "complete",
    });
    expect(
      archiveStatusLabel({
        record_count: 3,
        archive: "incomplete",
        prompt_trimmed: true,
        raw_missing: true,
        last_sequence: 3,
        anomaly_count: 1,
      }).archive,
    ).toBe("原始档案缺失或尚未完成");
  });
});

describe("archive status rendering", () => {
  it("keeps trimming visible when raw records are missing", () => {
    const root = session({});
    render(
      <ContextPanel
        session={root}
        sessions={[root]}
        messages={[]}
        rawArchiveStatus={{
          record_count: 3,
          archive: "incomplete",
          prompt_trimmed: true,
          raw_missing: true,
          last_sequence: 3,
          anomaly_count: 1,
        }}
      />,
    );
    expect(screen.getByText("上下文已裁剪，但部分原始档案缺失")).toBeInTheDocument();
    expect(screen.getByText("原始档案缺失或尚未完成")).toBeInTheDocument();
    expect(screen.queryByText("完整原始记录仍保留")).not.toBeInTheDocument();
  });
});
