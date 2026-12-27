import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient, type Artifact, type Message, type Session, type User } from "@sextans/api-client";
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
  title: "高镍三元电解液实验材料编写",
  status: "active",
  depth: 2,
  parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null,
};

const message: Message = {
  id: "m1",
  session_id: "s1",
  role: "assistant",
  seq: 1,
  content: [{ type: "text", text: "已生成实验方案。" }],
  artifact_refs: [],
  skill_activations: [],
  created_at: "2026-01-01T00:00:00Z",
};

const planArtifact: Artifact = {
  id: "art-plan-1",
  tenant_id: "t1",
  session_id: "s1",
  artifact_type: "experiment_plan",
  title: "实验方案：高镍三元电解液候选配方 A",
  summary: "电解液配制实验方案（v2），含 1 个章节、1 个步骤、1 项物料",
  payload: {
    template_name: "电解液配制实验方案",
    template_version: 2,
    sections: [{ title: "实验目的", content: "验证成膜性能" }],
    steps: [{ order: 1, title: "原料称量", description: "称量各组分", duration_min: 30 }],
    bill_of_materials: [
      { name: "碳酸乙烯酯", role: "溶剂", ratio: 0.3, amount: 30, unit: "g" },
    ],
  },
  status: "pending_review",
  created_at: "2026-01-01T00:00:00Z",
};

function fakeSource(): EventSource {
  return { close: vi.fn(), onerror: null } as unknown as EventSource;
}

function fakeApi(overrides: Partial<ApiClient> = {}): ApiClient {
  return {
    listSessions: vi.fn().mockResolvedValue([session]),
    getSession: vi.fn().mockResolvedValue(session),
    listMessages: vi.fn().mockResolvedValue([message]),
    listArtifacts: vi.fn().mockResolvedValue([planArtifact]),
    decideArtifact: vi.fn(),
    exportArtifact: vi.fn().mockResolvedValue({
      artifact: { ...planArtifact, object_key: "artifacts/t1/s1/art-plan-1/experiment_plan.docx" },
      export: {
        artifact_id: "art-plan-1",
        format: "docx",
        object_key: "artifacts/t1/s1/art-plan-1/experiment_plan.docx",
        filename: "experiment-plan-art-plan-1.docx",
        content_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        size: 1024,
      },
    }),
    downloadArtifact: vi
      .fn()
      .mockResolvedValue({ blob: new Blob(["docx"]), filename: "experiment-plan-art-plan-1.docx" }),
    createSession: vi.fn().mockResolvedValue(session),
    sendMessage: vi.fn(),
    stopRun: vi.fn(),
    openEventStream: vi.fn().mockReturnValue(fakeSource()),
    logout: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  } as unknown as ApiClient;
}

describe("Workspace experiment plan export", () => {
  it("exports the experiment plan as Word and downloads the file", async () => {
    const api = fakeApi();
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const center = screen.getByRole("main");
    expect(await within(center).findByText("实验方案：高镍三元电解液候选配方 A")).toBeInTheDocument();
    expect(within(center).getByText("碳酸乙烯酯")).toBeInTheDocument();

    fireEvent.click(within(center).getByRole("button", { name: "导出 Word" }));
    await waitFor(() =>
      expect(api.exportArtifact).toHaveBeenCalledWith("s1", "art-plan-1", "docx"),
    );
    await waitFor(() =>
      expect(api.downloadArtifact).toHaveBeenCalledWith("s1", "art-plan-1", "docx"),
    );
    expect(within(center).queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows an error when export fails", async () => {
    const api = fakeApi({
      exportArtifact: vi.fn().mockRejectedValue(new Error("boom")),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const center = screen.getByRole("main");
    await within(center).findByText("实验方案：高镍三元电解液候选配方 A");
    fireEvent.click(within(center).getByRole("button", { name: "导出 PDF" }));
    expect(await within(center).findByRole("alert")).toHaveTextContent("导出失败，请重试");
    expect(api.downloadArtifact).not.toHaveBeenCalled();
  });

  it("shows the offending field when export rejects a non-compliant plan", async () => {
    const api = fakeApi({
      exportArtifact: vi.fn().mockRejectedValue(
        new ApiError(400, "INVALID_INPUT", "ratio must be <= 1", null, {
          artifact_type: "experiment_plan",
          violations: [
            {
              artifact_type: "experiment_plan",
              path: "bill_of_materials[0].ratio",
              rule: "maximum",
              message: "ratio must be <= 1",
            },
          ],
        }),
      ),
    });
    render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
    const center = screen.getByRole("main");
    await within(center).findByText("实验方案：高镍三元电解液候选配方 A");
    fireEvent.click(within(center).getByRole("button", { name: "导出 PDF" }));
    const alerts = await within(center).findAllByRole("alert");
    expect(alerts).toHaveLength(1);
    expect(alerts[0]).toHaveTextContent("导出失败");
    expect(alerts[0]).toHaveTextContent("bill_of_materials[0].ratio");
    expect(alerts[0]).toHaveTextContent("ratio must be <= 1");
    expect(api.downloadArtifact).not.toHaveBeenCalled();
  });
});
