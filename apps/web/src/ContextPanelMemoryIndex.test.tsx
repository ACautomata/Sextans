import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { Session } from "@sextans/api-client";
import { ContextPanel } from "./components/ContextPanel";

const session: Session = {
  id: "s1", tenant_id: "t1", user_id: "u1", kind: "research_task", stage: null,
  title: "核验任务", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", last_message_at: null,
};

describe("ContextPanel semantic memory indexes", () => {
  it("distinguishes agent summaries and SQL indexes and links every original fact", () => {
    render(<ContextPanel session={session} sessions={[session]} messages={[]} memoryIndexes={[{
      schema_version: "1", index_id: "i1", tenant_id: "t1", session_id: "s1", version: 2,
      idempotency_key: "key", reason: "保存关键确定性核验", summary: "Agent 摘要，不是发布凭证",
      tags: ["validation"], record_refs: [{ record_id: "r1", kind: "domain.validation.completed", sequence: 8, sha256: "a".repeat(64), role: "member" }],
      content_sha256: "b".repeat(64), user_id: "u1", actor_id: "main", actor_kind: "main_assistant", actor_role: "member", created_at: "2026-01-01T00:00:00Z", provenance: "agent_summary",
    }]} />);
    expect(screen.getByText("保存关键确定性核验")).toBeInTheDocument();
    expect(screen.getByText("Agent 摘要，不是发布凭证")).toBeInTheDocument();
    expect(screen.getByText("SQL 索引 · 版本 2")).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "原始事实 #8" });
    expect(link).toHaveAttribute("href", "/api/sessions/s1/raw-records/r1");
    expect(screen.getByText(/domain.validation.completed/)).toBeInTheDocument();
  });
});
