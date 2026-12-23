import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { Artifact, Message, Session } from "@sextans/api-client";
import { ContextPanel } from "./ContextPanel";

const session: Session = {
  id: "s1",
  tenant_id: "t1",
  user_id: "u1",
  kind: "legacy_stage",
  stage: "molecule",
  title: "高镍三元电解液添加剂筛查",
  status: "active",
  depth: 0,
  parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null,
};

const artifact: Artifact = {
  id: "art-1",
  tenant_id: "t1",
  session_id: "s1",
  artifact_type: "molecule_candidates",
  title: "候选分子（2 个）",
  summary: "已排序",
  payload: {},
  status: "approved",
  created_at: "2026-01-01T00:00:00Z",
};

const message: Message = {
  id: "m1",
  session_id: "s1",
  seq: 1,
  role: "system",
  content: [{ type: "text", text: "已启用能力：配方筛查" }],
  artifact_refs: [],
  skill_activations: [{ skill_id: "formulation_screening", action: "activated" }],
  created_at: "2026-01-01T00:00:00Z",
};

describe("ContextPanel with artifacts and active skills", () => {
  it("shows artifact titles with status and active capabilities in Chinese", () => {
    render(
      <ContextPanel
        session={session}
        sessions={[session]}
        messages={[message]}
        artifacts={[artifact]}
        activeSkills={["molecule_screening", "formulation_screening"]}
      />,
    );
    const pane = screen.getByRole("complementary", { name: "上下文面板" });
    expect(within(pane).getByText("分子筛查")).toBeInTheDocument();
    expect(within(pane).getByText("配方筛查")).toBeInTheDocument();
    expect(within(pane).getByText("候选分子（2 个）")).toBeInTheDocument();
    expect(within(pane).getByText("已确认")).toBeInTheDocument();
  });

  it("reflects deactivated capabilities from message history", () => {
    const deactivated: Message = {
      ...message,
      id: "m2",
      seq: 2,
      content: [{ type: "text", text: "已停用能力：分子筛查" }],
      skill_activations: [{ skill_id: "molecule_screening", action: "deactivated" }],
    };
    render(
      <ContextPanel
        session={session}
        sessions={[session]}
        messages={[
          {
            ...message,
            skill_activations: [{ skill_id: "molecule_screening", action: "activated" }],
          },
          deactivated,
        ]}
      />,
    );
    expect(screen.getByText("暂无已启用能力")).toBeInTheDocument();
  });
});
