import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ApiClient, Artifact, Message, SSEEvent, Session, User } from "@sextans/api-client";
import { Workspace } from "./components/Workspace";

const user: User = {
  id: "u1",
  tenant_id: "t1",
  username: "lin",
  display_name: "林工",
  role: "member",
};

const session: Session = {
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

const message: Message = {
  id: "m1",
  session_id: "s1",
  seq: 1,
  role: "assistant",
  content: [{ type: "text", text: "已整理候选分子。" }],
  artifact_refs: [],
  skill_activations: [],
  created_at: "2026-01-01T00:00:00Z",
};

const artifact: Artifact = {
  id: "art-1",
  tenant_id: "t1",
  session_id: "s1",
  artifact_type: "molecule_candidates",
  title: "候选分子（1 个）",
  summary: "已按 1 个候选分子排序",
  payload: {
    candidates: [
      {
        molecule_id: "M-002",
        name: "碳酸乙烯酯",
        rank: 1,
        properties: { homo_ev: -7.1 },
        rationale: "HOMO 能级 -7.1（权重 -1，越低越好）",
      },
    ],
  },
  status: "pending_review",
  created_at: "2026-01-01T00:00:00Z",
};

function fakeSource(): EventSource {
  return { close: vi.fn(), onerror: null } as unknown as EventSource;
}

function sseEvent(type: SSEEvent["type"], data: Record<string, unknown>, id = "1-0"): SSEEvent {
  return {
    schema_version: "1",
    id,
    type,
    session_id: "s1",
    data,
    created_at: "2026-01-01T00:00:00Z",
  };
}

function fakeApi(overrides: Partial<ApiClient> = {}): ApiClient {
  return {
    listSessions: vi.fn().mockResolvedValue([session]),
    getSession: vi.fn().mockResolvedValue(session),
    listMessages: vi.fn().mockResolvedValue([message]),
    listArtifacts: vi.fn().mockResolvedValue([]),
    decideArtifact: vi.fn().mockImplementation((_s: string, _a: string, action: string, payload?: Record<string, unknown>) =>
      Promise.resolve({
        ...artifact,
        status: action === "reject" ? "rejected" : "approved",
        payload: payload ?? artifact.payload,
      }),
    ),
    createSession: vi.fn().mockResolvedValue(session),
    sendMessage: vi.fn().mockResolvedValue({ message, run_id: "r1" }),
    stopRun: vi.fn().mockResolvedValue({ cancelled: true }),
    openEventStream: vi.fn().mockReturnValue(fakeSource()),
    logout: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  } as unknown as ApiClient;
}

describe("Workspace artifacts and active capabilities", () => {
  it("loads persisted artifacts and lets the user confirm a molecule candidate card", async () => {
    const api = fakeApi({ listArtifacts: vi.fn().mockResolvedValue([artifact]) });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);

    const center = screen.getByRole("main");
    expect(await within(center).findByText("候选分子（1 个）")).toBeInTheDocument();
    expect(within(center).getByText("M-002")).toBeInTheDocument();
    expect(within(center).getByText("碳酸乙烯酯")).toBeInTheDocument();
    expect(within(center).getByText("HOMO -7.1")).toBeInTheDocument();

    fireEvent.click(within(center).getByRole("button", { name: "确认" }));
    await waitFor(() =>
      expect(api.decideArtifact).toHaveBeenCalledWith("s1", "art-1", "confirm", undefined),
    );
    expect(await within(center).findByText("已确认 · 可作为交接的引用产物")).toBeInTheDocument();
    const context = screen.getByRole("complementary", { name: "上下文面板" });
    expect(within(context).getByText("候选分子（1 个）")).toBeInTheDocument();
    expect(within(context).getByText("已确认")).toBeInTheDocument();
  });

  it("renders artifact.created and skill.activated events from the stream", async () => {
    let emit: ((event: SSEEvent) => void) | null = null;
    const api = fakeApi({
      openEventStream: vi.fn().mockImplementation((_id, onEvent) => {
        emit = onEvent;
        return fakeSource();
      }),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    await screen.findByText("已整理候选分子。");

    act(() => {
      emit?.(
        sseEvent(
          "skill.activated",
          {
            schema_version: "1",
            tenant_id: "t1",
            skill_id: "formulation_screening",
            name: "配方筛查",
            action: "activated",
            active_skills: ["molecule_screening", "formulation_screening"],
          },
          "2-0",
        ),
      );
      emit?.(
        sseEvent(
          "artifact.created",
          {
            schema_version: "1",
            tenant_id: "t1",
            artifact_id: "art-9",
            artifact_type: "molecule_candidates",
            title: "候选分子（1 个）",
            summary: "已排序",
            payload: artifact.payload,
            refs: ["art-9"],
            tool_call_id: "call-rank",
          },
          "3-0",
        ),
      );
    });

    const center = screen.getByRole("main");
    expect(await within(center).findByText("候选分子（1 个）")).toBeInTheDocument();
    const context = screen.getByRole("complementary", { name: "上下文面板" });
    expect(within(context).getByText("分子筛查")).toBeInTheDocument();
    expect(within(context).getByText("配方筛查")).toBeInTheDocument();
  });

  it("sends edited candidate payloads through decideArtifact", async () => {
    const api = fakeApi({ listArtifacts: vi.fn().mockResolvedValue([artifact]) });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const center = screen.getByRole("main");
    await within(center).findByText("候选分子（1 个）");
    fireEvent.click(within(center).getByRole("button", { name: "编辑" }));
    fireEvent.change(within(center).getByLabelText("名称"), { target: { value: "碳酸乙烯酯（优选）" } });
    fireEvent.click(within(center).getByRole("button", { name: "保存" }));
    await waitFor(() => expect(api.decideArtifact).toHaveBeenCalledOnce());
    const [, , action, payload] = (api.decideArtifact as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(action).toBe("edit");
    expect(payload.candidates[0].name).toBe("碳酸乙烯酯（优选）");
  });
});
