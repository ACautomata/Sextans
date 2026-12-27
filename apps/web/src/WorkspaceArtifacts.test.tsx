import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient, type Artifact, type Message, type SSEEvent, type Session, type User } from "@sextans/api-client";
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
  kind: "research_task",
  stage: null,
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

    fireEvent.click(within(center).getByRole("button", { name: "确认产物" }));
    await waitFor(() =>
      expect(api.decideArtifact).toHaveBeenCalledWith("s1", "art-1", "confirm", undefined),
    );
    expect(await within(center).findByText("已确认")).toBeInTheDocument();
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
            refs: ["art-9", "literature-1"],
            revision: 2,
            supersedes_artifact_id: "art-1",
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
    expect(within(center).getByText("版本 2")).toBeInTheDocument();
    expect(within(center).getByText("替代版本 art-1")).toBeInTheDocument();
  });

  it("disables artifact actions and the review-mode toggle in a read-only handed-off session", async () => {
    const readOnlySession: Session = { ...session, read_only: true };
    const api = fakeApi({
      listSessions: vi.fn().mockResolvedValue([readOnlySession]),
      getSession: vi.fn().mockResolvedValue(readOnlySession),
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const center = screen.getByRole("main");
    expect(await within(center).findByText("候选分子（1 个）")).toBeInTheDocument();
    expect(within(center).getByText("来自上级会话，只读")).toBeInTheDocument();
    expect(within(center).queryByRole("button", { name: "确认产物" })).not.toBeInTheDocument();
    expect(within(center).queryByRole("button", { name: "编辑产物" })).not.toBeInTheDocument();
    expect(within(center).queryByRole("button", { name: "拒绝产物" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "切换为手动审核" })).toBeDisabled();
  });

  it.each([
    [new ApiError(400, "INVALID_INPUT", "ratio must be <= 1"), "保存失败，修改已保留，请重试"],
    [new ApiError(429, "RATE_LIMITED", "too many requests", 12), "操作过于频繁，请 12 秒后重试"],
  ] as const)("keeps the edited draft and shows one error on %s", async (error, expected) => {
    const api = fakeApi({
      listArtifacts: vi.fn().mockResolvedValue([artifact]),
      decideArtifact: vi.fn().mockRejectedValue(error),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const center = screen.getByRole("main");
    await within(center).findByText("候选分子（1 个）");
    fireEvent.click(within(center).getByRole("button", { name: "编辑产物" }));
    fireEvent.change(within(center).getByLabelText("名称"), {
      target: { value: "碳酸乙烯酯（待保存）" },
    });
    fireEvent.click(within(center).getByRole("button", { name: "保存修改" }));
    expect(await within(center).findByText(expected)).toBeInTheDocument();
    expect(within(center).getAllByRole("alert")).toHaveLength(1);
    expect(within(center).getByLabelText("名称")).toHaveValue("碳酸乙烯酯（待保存）");
  });

  it("applies the server-authoritative plan title after saving an edit", async () => {
    const planArtifact: Artifact = {
      id: "art-plan-1",
      tenant_id: "t1",
      session_id: "s1",
      artifact_type: "experiment_plan",
      title: "实验方案：旧标题",
      summary: "实验方案摘要",
      payload: {
        template_id: "electrolyte_preparation",
        template_name: "电解液配制实验方案",
        template_version: 1,
        title: "实验方案：旧标题",
        objective: "",
        sections: [],
        steps: [],
        bill_of_materials: [],
        params: {},
        evidence_refs: [],
      },
      status: "pending_review",
      created_at: "2026-01-01T00:00:00Z",
    };
    const decideArtifact = vi
      .fn()
      .mockImplementation(
        (_sessionId: string, _artifactId: string, _action: string, payload: Record<string, unknown>) =>
          Promise.resolve({
            ...planArtifact,
            id: "art-plan-2",
            revision: 2,
            supersedes_artifact_id: "art-plan-1",
            refs: ["art-plan-2", "literature-1"],
            status: "pending_review",
            title: payload.title,
            payload,
          }),
      );
    const api = fakeApi({
      listArtifacts: vi.fn().mockResolvedValue([planArtifact]),
      decideArtifact,
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const center = screen.getByRole("main");
    expect(await within(center).findByText("实验方案：旧标题")).toBeInTheDocument();
    fireEvent.click(within(center).getByRole("button", { name: "编辑产物" }));
    fireEvent.change(within(center).getByLabelText("实验方案标题"), {
      target: { value: "实验方案：新标题" },
    });
    fireEvent.click(within(center).getByRole("button", { name: "保存修改" }));
    expect(
      await within(center).findByRole("heading", { name: "实验方案：新标题" }),
    ).toBeInTheDocument();
    expect(within(center).queryByLabelText("实验方案标题")).not.toBeInTheDocument();
    expect(within(center).getByText("版本 2")).toBeInTheDocument();
    expect(within(center).getByText("替代版本 art-plan-1")).toBeInTheDocument();
    expect(decideArtifact.mock.calls[0][3].title).toBe("实验方案：新标题");
  });

  it("sends edited candidate payloads through decideArtifact", async () => {
    const api = fakeApi({ listArtifacts: vi.fn().mockResolvedValue([artifact]) });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const center = screen.getByRole("main");
    await within(center).findByText("候选分子（1 个）");
    fireEvent.click(within(center).getByRole("button", { name: "编辑产物" }));
    fireEvent.change(within(center).getByLabelText("名称"), { target: { value: "碳酸乙烯酯（优选）" } });
    fireEvent.click(within(center).getByRole("button", { name: "保存修改" }));
    await waitFor(() => expect(api.decideArtifact).toHaveBeenCalledOnce());
    const [, , action, payload] = (api.decideArtifact as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(action).toBe("edit");
    expect(payload.candidates[0].name).toBe("碳酸乙烯酯（优选）");
  });

  const nonCompliantPlan: Artifact = {
    id: "art-plan-bad",
    tenant_id: "t1",
    session_id: "s1",
    artifact_type: "experiment_plan",
    title: "实验方案：历史方案",
    summary: "历史实验方案",
    payload: {
      template_id: "electrolyte_preparation",
      template_name: "电解液配制实验方案",
      template_version: 1,
      title: "实验方案：历史方案",
      objective: "",
      sections: [],
      steps: [],
      bill_of_materials: [
        { name: "碳酸乙烯酯", role: "溶剂", ratio: 1.2, amount: 30, unit: "g", note: "" },
      ],
      params: {},
      evidence_refs: [],
    },
    status: "pending_review",
    created_at: "2026-01-01T00:00:00Z",
  };

  const ratioViolation = {
    artifact_type: "experiment_plan",
    path: "bill_of_materials[0].ratio",
    rule: "maximum",
    message: "ratio must be <= 1",
  };

  it("shows one actionable error when confirming historical non-compliant data and keeps reject available", async () => {
    const decideArtifact = vi
      .fn()
      .mockRejectedValueOnce(
        new ApiError(400, "INVALID_INPUT", "ratio must be <= 1", null, {
          artifact_type: "experiment_plan",
          violations: [ratioViolation],
        }),
      )
      .mockResolvedValueOnce({ ...nonCompliantPlan, status: "rejected" });
    const api = fakeApi({
      listArtifacts: vi.fn().mockResolvedValue([nonCompliantPlan]),
      decideArtifact,
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const center = screen.getByRole("main");
    expect(await within(center).findByText("实验方案：历史方案")).toBeInTheDocument();

    fireEvent.click(within(center).getByRole("button", { name: "确认产物" }));
    const alerts = await within(center).findAllByRole("alert");
    expect(alerts).toHaveLength(1);
    expect(alerts[0]).toHaveTextContent("bill_of_materials[0].ratio");
    expect(alerts[0]).toHaveTextContent("ratio must be <= 1");
    expect(alerts[0]).toHaveTextContent("编辑");
    expect(within(center).getByText("待确认")).toBeInTheDocument();
    const rejectButton = within(center).getByRole("button", { name: "拒绝产物" });
    expect(rejectButton).toBeEnabled();

    fireEvent.click(rejectButton);
    expect(await within(center).findByText("已拒绝")).toBeInTheDocument();
    expect(within(center).queryByRole("alert")).not.toBeInTheDocument();
  });

  it("keeps the edit draft and reports the field error only inside the card on edit rejection", async () => {
    const api = fakeApi({
      listArtifacts: vi.fn().mockResolvedValue([nonCompliantPlan]),
      decideArtifact: vi.fn().mockRejectedValue(
        new ApiError(400, "INVALID_INPUT", "ratio must be <= 1", null, {
          artifact_type: "experiment_plan",
          violations: [ratioViolation],
        }),
      ),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const center = screen.getByRole("main");
    await within(center).findByText("实验方案：历史方案");
    fireEvent.click(within(center).getByRole("button", { name: "编辑产物" }));
    fireEvent.change(within(center).getByLabelText("实验方案标题"), {
      target: { value: "实验方案：修订稿" },
    });
    fireEvent.change(within(center).getByLabelText("物料配比 1"), {
      target: { value: "0.3" },
    });
    fireEvent.click(within(center).getByRole("button", { name: "保存修改" }));
    const alerts = await within(center).findAllByRole("alert");
    expect(alerts).toHaveLength(1);
    expect(alerts[0]).toHaveTextContent("保存失败，修改已保留");
    expect(alerts[0]).toHaveTextContent("bill_of_materials[0].ratio");
    expect(within(center).getByLabelText("实验方案标题")).toHaveValue("实验方案：修订稿");
    expect(within(center).getByLabelText("物料配比 1")).toHaveValue(0.3);
    expect(within(center).getByRole("button", { name: "保存修改" })).toBeInTheDocument();
  });
});
