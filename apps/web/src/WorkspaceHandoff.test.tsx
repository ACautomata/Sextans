import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  type ApiClient,
  type Artifact,
  type HandoffDocument,
  type Message,
  type Session,
  type User,
} from "@sextans/api-client";
import { LineagePane } from "./components/LineagePane";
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
  kind: "legacy_stage",
  stage: "molecule",
  title: "高镍三元电解液添加剂筛查",
  status: "active",
  depth: 0,
  parent_session_id: null,
  read_only: true,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null,
};

const childSession: Session = {
  ...rootSession,
  id: "s2",
  stage: "formulation",
  title: "高镍三元电解液添加剂筛查 · 配方筛查",
  depth: 1,
  parent_session_id: "s1",
  handoff_id: "h1",
  status: "initializing",
};

const draft: HandoffDocument = {
  id: "h1",
  handoff_id: "h1",
  tenant_id: "t1",
  from_session_id: "s1",
  to_session_id: null,
  from_stage: "molecule",
  to_stage: "formulation",
  instruction: "优先成膜性能",
  prompt: "基于候选分子筛选配方。",
  payload: {
    candidates: [
      { molecule_id: "M-001", name: "1,3-丙烷磺酸内酯", rank: 1, rationale: "成膜好" },
      { molecule_id: "M-002", name: "碳酸乙烯酯", rank: 2, rationale: "常规溶剂" },
    ],
    criteria: { weights: { homo_ev: -1.0 } },
    evidence_refs: ["P-1"],
  },
  artifact_refs: ["art-1"],
  suggested_skills: ["formulation_screening"],
  redaction_notes: [],
  status: "draft",
  created_by: "u1",
  created_at: "2026-01-01T00:00:00Z",
  confirmed_at: null,
  idempotency_key: null,
};

const confirmed: HandoffDocument = {
  ...draft,
  status: "confirmed",
  to_session_id: "s2",
  confirmed_at: "2026-01-01T00:01:00Z",
  idempotency_key: "idem-1",
};

const referencedArtifact: Artifact = {
  id: "art-1",
  tenant_id: "t1",
  session_id: "s1",
  artifact_type: "molecule_candidates",
  title: "候选分子（2 个）",
  summary: "已按性质排序",
  payload: {
    candidates: [
      { molecule_id: "M-001", name: "1,3-丙烷磺酸内酯", rank: 1, rationale: "成膜好" },
    ],
  },
  status: "pending_review",
  created_at: "2026-01-01T00:00:00Z",
};

const childMessages: Message[] = [
  {
    id: "m-child",
    session_id: "s2",
    seq: 1,
    role: "assistant",
    content: [{ type: "text", text: "已根据交接文档开始配方筛查。" }],
    artifact_refs: [],
    skill_activations: [],
    created_at: "2026-01-01T00:02:00Z",
  },
];

function fakeSource(): EventSource {
  return { close: vi.fn(), onerror: null } as unknown as EventSource;
}

function fakeApi(overrides: Partial<ApiClient> = {}): ApiClient {
  return {
    lineage: vi.fn().mockResolvedValue([
      { ...rootSession, children: [{ ...childSession, children: [] }] },
    ]),
    listSessions: vi.fn().mockResolvedValue([rootSession, childSession]),
    getSession: vi.fn().mockImplementation((id: string) =>
      Promise.resolve(id === "s2" ? childSession : rootSession),
    ),
    listMessages: vi.fn().mockImplementation((id: string) =>
      Promise.resolve(id === "s2" ? childMessages : []),
    ),
    listArtifacts: vi.fn().mockImplementation((id: string) =>
      Promise.resolve(id === "s1" ? [referencedArtifact] : []),
    ),
    listHandoffs: vi.fn().mockImplementation((id: string) =>
      Promise.resolve(
        id === "s2"
          ? { handoffs: [], incoming: confirmed }
          : { handoffs: [], incoming: null },
      ),
    ),
    getHandoffContext: vi.fn().mockImplementation((id: string) =>
      Promise.resolve(
        id === "s2"
          ? { handoff: confirmed, artifacts: [referencedArtifact] }
          : { handoff: null, artifacts: [] },
      ),
    ),
    createHandoffDraft: vi.fn().mockResolvedValue(draft),
    confirmHandoff: vi.fn().mockResolvedValue({ handoff: confirmed, session: childSession }),
    retryHandoffInitialization: vi.fn().mockResolvedValue({ ...childSession, status: "initializing" }),
    openEventStream: vi.fn().mockReturnValue(fakeSource()),
    logout: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  } as unknown as ApiClient;
}

describe("Workspace historical handoff browsing", () => {
  it("keeps the confirmed handoff, downstream context and referenced artifacts readable", async () => {
    const api = fakeApi();
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);

    expect(await screen.findByRole("heading", { name: rootSession.title ?? "" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /交接/ })).not.toBeInTheDocument();
    const lineage = screen.getByRole("complementary", { name: "会话脉络" });
    fireEvent.click(
      within(lineage).getByRole("button", {
        name: /高镍三元电解液添加剂筛查 · 配方筛查/,
      }),
    );

    expect(
      await screen.findByRole("heading", { name: "高镍三元电解液添加剂筛查 · 配方筛查" }),
    ).toBeInTheDocument();
    expect(await screen.findByText("已根据交接文档开始配方筛查。")).toBeInTheDocument();
    const main = screen.getByRole("main");
    expect(
      within(main).getByText("交接文档 · 来自「高镍三元电解液添加剂筛查」"),
    ).toBeInTheDocument();
    expect(within(main).getByText("基于候选分子筛选配方。")).toBeInTheDocument();
    expect(screen.getByText("来自上级会话 · 只读")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "拒绝" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "编辑" })).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText("历史阶段会话只读，可浏览消息、脉络、交接与产物")).toBeDisabled();
    const context = screen.getByRole("complementary", { name: "上下文面板" });
    expect(
      within(context).getByText("来自上级会话「高镍三元电解液添加剂筛查」"),
    ).toBeInTheDocument();
    expect(within(context).getByText("已确认")).toBeInTheDocument();
    expect(api.createHandoffDraft).not.toHaveBeenCalled();
    expect(api.confirmHandoff).not.toHaveBeenCalled();
  });

  it("preserves an initialization failure without offering a historical write action", async () => {
    const failedChild: Session = { ...childSession, status: "initializing_failed" };
    const api = fakeApi({
      lineage: vi.fn().mockResolvedValue([{ ...failedChild, children: [] }]),
      listSessions: vi.fn().mockResolvedValue([failedChild]),
      getSession: vi.fn().mockResolvedValue(failedChild),
      listMessages: vi.fn().mockResolvedValue([]),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);

    expect(
      await screen.findByText("下游会话初始化失败，交接文档已保留。"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByRole("main")).getByText("交接文档 · 来自「上级会话」"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重试初始化" })).not.toBeInTheDocument();
    expect(api.retryHandoffInitialization).not.toHaveBeenCalled();
  });

  it("does not offer a new handoff from a historical upstream session", async () => {
    const api = fakeApi({
      lineage: vi.fn().mockResolvedValue([{ ...rootSession, children: [] }]),
      listSessions: vi.fn().mockResolvedValue([rootSession]),
      getSession: vi.fn().mockResolvedValue(rootSession),
      listMessages: vi.fn().mockResolvedValue([]),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const input = await screen.findByPlaceholderText("历史阶段会话只读，可浏览消息、脉络、交接与产物");
    expect(input).toBeDisabled();
    expect(screen.queryByRole("button", { name: /交接/ })).not.toBeInTheDocument();
  });
});

describe("LineagePane forks and read-only", () => {
  it("marks forks and read-only upstream sessions", () => {
    const root = { ...rootSession, read_only: true };
    const forkA = { ...childSession, id: "s2", parent_session_id: "s1" };
    const forkB = {
      ...childSession,
      id: "s3",
      parent_session_id: "s1",
      title: "另一条路线",
      status: "archived" as const,
    };
    render(
      <LineagePane
        sessions={[root, forkA, forkB]}
        activeId="s1"
        onSelect={vi.fn()}
        onCreate={vi.fn()}
        onLogout={vi.fn()}
      />,
    );
    const pane = screen.getByRole("complementary", { name: "会话脉络" });
    expect(within(pane).getByText("分叉")).toBeInTheDocument();
    expect(within(pane).getByText(/· 只读/)).toBeInTheDocument();
    expect(within(pane).getByText(/已归档/)).toBeInTheDocument();
  });
});
