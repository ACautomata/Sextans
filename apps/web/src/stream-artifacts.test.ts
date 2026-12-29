import { describe, expect, it } from "vitest";
import type { SSEEvent } from "@sextans/api-client";
import { applyStreamEvent, emptyStreamState } from "./stream";

function event(type: SSEEvent["type"], data: Record<string, unknown>, id = "1-0"): SSEEvent {
  return {
    schema_version: "1",
    id,
    type,
    session_id: "s1",
    data,
    created_at: "2026-01-01T00:00:00Z",
  };
}

function artifactData(artifactId = "art-1") {
  return {
    schema_version: "1",
    tenant_id: "t1",
    artifact_id: artifactId,
    artifact_type: "molecule_candidates",
    title: "候选分子（2 个）",
    summary: "已按 2 个候选分子排序",
    payload: {
      candidates: [
        { molecule_id: "M-002", name: "碳酸乙烯酯", rank: 1, rationale: "HOMO 能级 -7.1" },
      ],
    },
    refs: [artifactId],
    tool_call_id: "call-rank",
  };
}

describe("artifact and skill events", () => {
  it("starts with no artifacts and no active skills", () => {
    expect(emptyStreamState.artifacts).toEqual([]);
    expect(emptyStreamState.activeSkills).toEqual([]);
  });

  it("adds an artifact from artifact.created and ignores replay of an existing artifact", () => {
    const state = applyStreamEvent(
      emptyStreamState,
      event("artifact.created", artifactData(), "1-0"),
    );
    expect(state.artifacts).toHaveLength(1);
    expect(state.artifacts[0].id).toBe("art-1");
    expect(state.artifacts[0].artifact_type).toBe("molecule_candidates");
    expect(state.artifacts[0].status).toBe("pending_review");
    expect(state.artifacts[0].title).toBe("候选分子（2 个）");
    expect(state.artifacts[0].payload.candidates).toBeDefined();

    const replayed = applyStreamEvent(
      state,
      event("artifact.created", artifactData(), "1-0"),
    );
    expect(replayed.artifacts).toHaveLength(1);
  });

  it("keeps the deterministic validation state and report from artifact.created for native display and free views", () => {
    const report = {
      status: "passed",
      passed: true,
      scope: { covered: ["ratio.sum"], limitations: ["仅通过当前编码规则"] },
      violations: [],
      warnings: [],
      indeterminate: [],
    };
    const state = applyStreamEvent(
      emptyStreamState,
      event("artifact.created", {
        ...artifactData(),
        validation_state: "verified",
        validation: report,
      }, "2-0"),
    );
    expect(state.artifacts).toHaveLength(1);
    expect(state.artifacts[0].validation_state).toBe("verified");
    expect(state.artifacts[0].validation_report).toEqual(report);
  });

  it("keeps an approved edited artifact intact when artifact.created is replayed", () => {
    const editedPayload = {
      candidates: [
        { molecule_id: "M-002", name: "碳酸乙烯酯", rank: 1, rationale: "用户编辑后的排序" },
      ],
    };
    const existing = {
      id: "art-1",
      tenant_id: "t1",
      session_id: "s1",
      artifact_type: "molecule_candidates" as const,
      title: "候选分子（2 个）",
      summary: "已按 2 个候选分子排序",
      payload: editedPayload,
      status: "approved" as const,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T01:00:00Z",
    };
    const state = {
      ...emptyStreamState,
      artifacts: [existing],
    };
    const replayed = applyStreamEvent(
      state,
      event("artifact.created", artifactData(), "1-0"),
    );
    expect(replayed.artifacts).toEqual([{ ...existing, tool_call_id: "call-rank" }]);
  });

  it("tracks skill.activated and skill.deactivated events", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event(
        "skill.activated",
        {
          schema_version: "1",
          tenant_id: "t1",
          skill_id: "formulation_screening",
          name: "配方筛查",
          action: "activated",
          active_skills: ["molecule_screening", "formulation_screening"],
        },
        "1-0",
      ),
    );
    expect(state.activeSkills).toEqual(["molecule_screening", "formulation_screening"]);

    state = applyStreamEvent(
      state,
      event(
        "skill.deactivated",
        {
          schema_version: "1",
          tenant_id: "t1",
          skill_id: "molecule_screening",
          name: "分子筛查",
          action: "deactivated",
          active_skills: ["formulation_screening"],
        },
        "1-1",
      ),
    );
    expect(state.activeSkills).toEqual(["formulation_screening"]);
  });

  it("falls back to adding or removing the single skill when active_skills is absent", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event(
        "skill.activated",
        { tenant_id: "t1", skill_id: "literature_search", name: "文献检索", action: "activated" },
        "1-0",
      ),
    );
    expect(state.activeSkills).toEqual(["literature_search"]);
    state = applyStreamEvent(
      state,
      event(
        "skill.deactivated",
        { tenant_id: "t1", skill_id: "literature_search", name: "文献检索", action: "deactivated" },
        "1-1",
      ),
    );
    expect(state.activeSkills).toEqual([]);
  });
});
