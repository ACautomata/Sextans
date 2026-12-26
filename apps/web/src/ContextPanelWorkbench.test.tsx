import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { Artifact, RawArchiveRecord, RawArchiveStatus, Session } from "@sextans/api-client";
import { ContextPanel } from "./components/ContextPanel";

const session: Session = {
  id: "s1", tenant_id: "t1", user_id: "u1", kind: "research_task", stage: null,
  title: "核验任务", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", last_message_at: null,
};

const baseStatus: RawArchiveStatus = {
  record_count: 2, archive: "incomplete", prompt_trimmed: true, raw_missing: true,
  last_sequence: 2, anomaly_count: 0,
};

const rawRecord: RawArchiveRecord = {
  id: "r1", tenant_id: "t1", session_id: "s1", user_id: "u1", run_id: "run-1", sequence: 1,
  actor_kind: "main_assistant", actor_id: "main", role: "member", kind: "domain.validation.completed",
  payload: { ok: true }, payload_text: '{"ok":true}', sha256: "a".repeat(64), source: "raw_runtime",
  integrity: "complete", integrity_verified: true, history_completeness: "complete",
  correlation_id: null, causation_id: null, references: [], created_at: "2026-01-01T00:00:00Z",
};

describe("ContextPanel archive diagnostics", () => {
  it("distinguishes unavailable status, object incompleteness and historical limited content", () => {
    const { rerender } = render(
      <ContextPanel session={session} sessions={[session]} messages={[]} rawArchiveError="原始档案状态暂不可用" />,
    );
    expect(screen.getByText("原始档案状态暂不可用")).toBeInTheDocument();

    rerender(
      <ContextPanel
        session={session}
        sessions={[session]}
        messages={[]}
        rawArchiveStatus={{
          ...baseStatus, archive: "incomplete", object_incomplete: true, historical_limited: false,
          pending_count: 1, anomaly_count: 1,
        }}
        rawArchiveAnomalies={[{
          kind: "missing_object", object_key: "raw/missing.json", record_id: "r2", detail: "对象不存在",
        }]}
        rawArchiveRecords={[rawRecord]}
      />,
    );
    expect(screen.getAllByText(/对象不完整/).length).toBeGreaterThan(0);
    expect(screen.getByText("待完成对象 1 项")).toBeInTheDocument();
    expect(screen.getByText("对象异常 1 项")).toBeInTheDocument();
    expect(screen.getByText(/缺失记录 · raw\/missing.json/)).toBeInTheDocument();
    expect(screen.getByText(/原始事实记录（1 条）/)).toBeInTheDocument();
    expect(screen.getByText(/domain\.validation\.completed/)).toBeInTheDocument();

    rerender(
      <ContextPanel
        session={session}
        sessions={[session]}
        messages={[]}
        rawArchiveStatus={{
          ...baseStatus, archive: "incomplete", object_incomplete: false, historical_limited: true,
          pending_count: 0, anomaly_count: 0, limited_count: 2,
        }}
      />,
    );
    expect(screen.getByText(/历史记录有限/)).toBeInTheDocument();
    expect(screen.queryByText(/对象不完整/)).not.toBeInTheDocument();
    expect(screen.getByText(/历史有限记录 2 条/)).toBeInTheDocument();
    expect(screen.getByText(/上下文已裁剪，不代表原始事实丢失/)).toBeInTheDocument();
    expect(screen.queryByText("原始档案缺失或尚未完成")).not.toBeInTheDocument();
  });

  it("keeps not_declared distinct from incomplete", () => {
    render(
      <ContextPanel
        session={session}
        sessions={[session]}
        messages={[]}
        rawArchiveStatus={{
          record_count: 0, archive: "not_declared", prompt_trimmed: false, raw_missing: true,
          last_sequence: null, anomaly_count: 0, pending_count: 0, limited_count: 0,
          object_incomplete: false, historical_limited: false,
        }}
      />,
    );
    expect(screen.getByText("尚未声明原始档案")).toBeInTheDocument();
  });
});

describe("ContextPanel provenance and ownership", () => {
  it("shows hot note ownership, version, revision and original fact links", () => {
    render(
      <ContextPanel
        session={session}
        sessions={[session]}
        messages={[]}
        hotNote={{
          schema_version: "1", ok: true, session_id: "s1", version: 2,
          note: {
            schema_version: "1", revision_id: "rev-2", tenant_id: "t1", session_id: "s1", version: 2,
            content: {
              goal: "目标", hotspots: ["热点"], hypotheses: [], unresolved_questions: [],
              retrieval_manual: "SELECT 1", source_refs: ["r1"],
            },
            content_sha256: "a".repeat(64), previous_sha256: null, author_id: "main",
            created_at: "2026-01-01T00:00:00Z", provenance: "agent_summary",
          },
        }}
      />,
    );
    expect(screen.getByText("版本 2")).toBeInTheDocument();
    expect(screen.getByText(/作者：main/)).toBeInTheDocument();
    expect(screen.getByText(/修订 rev-2/)).toBeInTheDocument();
    expect(screen.getByText(/主助手摘要 · 仅笔记/)).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "原始事实依据 #1" });
    expect(link).toHaveAttribute("href", "/api/sessions/s1/raw-records/r1");
  });

  it("shows artifact validation state and handoff creator status in the right panel", () => {
    const artifact: Artifact = {
      id: "art-1", tenant_id: "t1", session_id: "s1", artifact_type: "formulation_candidates",
      title: "候选配方", summary: "摘要", payload: {}, status: "pending_review",
      validation_state: "verified", validation_report: { status: "passed_with_warnings", scope: { covered: ["ratio.sum"], limitations: [] } },
      created_at: "2026-01-01T00:00:00Z",
    };
    render(
      <ContextPanel
        session={session}
        sessions={[session]}
        messages={[]}
        artifacts={[artifact]}
        handoffs={{
          incoming: null,
          handoffs: [{
            id: "h1", handoff_id: "h1", tenant_id: "t1", from_session_id: "s1", to_session_id: null,
            from_stage: "formulation", to_stage: "material", instruction: "编写材料", prompt: "交接内容",
            payload: {}, artifact_refs: [], suggested_skills: [], redaction_notes: [], status: "confirmed",
            created_by: "u1", created_at: "2026-01-01T00:00:00Z", confirmed_at: null, idempotency_key: null,
          }],
        }}
      />,
    );
    const panel = screen.getByRole("complementary", { name: "上下文面板" });
    expect(within(panel).getByText("带警告通过")).toBeInTheDocument();
    expect(within(panel).getByText(/创建者：u1/)).toBeInTheDocument();
    expect(within(panel).getAllByText(/已确认/).length).toBeGreaterThan(0);
  });
});
