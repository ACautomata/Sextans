import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ApiClient, Message, Session, User } from "@sextans/api-client";
import { Workspace } from "./components/Workspace";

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
  stage: "molecule",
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

function fakeApi(overrides: Partial<ApiClient> = {}): ApiClient {
  const fakeSource = { close: vi.fn(), onerror: null } as unknown as EventSource;
  return {
    listSessions: vi.fn().mockResolvedValue([rootSession, childSession]),
    listMessages: vi.fn().mockResolvedValue(messages),
    createSession: vi.fn().mockResolvedValue(childSession),
    sendMessage: vi.fn().mockResolvedValue({
      message: { ...messages[0], id: "m3", seq: 3, content: [{ type: "text", text: "筛选含硫添加剂" }] },
      run_id: "r1",
    }),
    openEventStream: vi.fn().mockReturnValue(fakeSource),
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
    expect(screen.getByRole("button", { name: "交接 → 配方筛查" })).toBeInTheDocument();
    expect(screen.getByText("林工")).toBeInTheDocument();

    // Lineage tree
    expect(within(lineage).getByText("会话脉络")).toBeInTheDocument();
    expect(within(lineage).getByText("NCM811 电解液配方筛查（PS 路线）")).toBeInTheDocument();
    expect(within(lineage).getByText("下游会话")).toBeInTheDocument();

    // Message stream
    expect(within(center).getByText("用户指令")).toBeInTheDocument();
    expect(within(center).getByText("找适合高镍三元电解液的成膜添加剂")).toBeInTheDocument();
    expect(within(center).getByText("我先检索文献与专利。")).toBeInTheDocument();

    // Context panel populated from available data
    expect(within(context).getByText("分子筛查")).toBeInTheDocument();
    expect(within(context).getByText("文献检索")).toBeInTheDocument();
    expect(within(context).getByText("产物 1")).toBeInTheDocument();
    expect(
      within(context).getByText("→ 下游会话「NCM811 电解液配方筛查（PS 路线）」"),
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
      expect(api.sendMessage).toHaveBeenCalledWith("s1", "筛选含硫添加剂"),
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

  it("never shows framework or AI terminology in the workbench", async () => {
    const api = fakeApi();
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByRole("complementary", { name: "会话脉络" });
    const text = document.body.textContent ?? "";
    expect(text).not.toMatch(/Loop|LLM|MCP|Skill|Agent|HITL|auto_review|EvidenceCard|prompt/i);
  });
});
