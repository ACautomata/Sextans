import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { Session } from "@sextans/api-client";
import { ContextPanel } from "./components/ContextPanel";

const session: Session = {
  id: "s1", tenant_id: "t1", user_id: "u1", kind: "research_task", stage: null,
  title: "低温配方", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", last_message_at: null,
};

describe("ContextPanel hot note", () => {
  it("labels the current note as an agent summary and shows its version", () => {
    render(<ContextPanel session={session} sessions={[session]} messages={[]} hotNote={{
      schema_version: "1", ok: true, session_id: "s1", version: 3, note: {
        schema_version: "1", revision_id: "r1", tenant_id: "t1", session_id: "s1", version: 3,
        content: { goal: "验证低温配方", hotspots: ["离子电导率"], hypotheses: [], unresolved_questions: ["盐浓度？"], retrieval_manual: "SELECT ...", source_refs: [] },
        content_sha256: "a".repeat(64), previous_sha256: null, author_id: "u1", created_at: "2026-01-01T00:00:00Z", provenance: "agent_summary",
      },
    }} />);
    expect(screen.getByText("热点笔记")).toBeInTheDocument();
    expect(screen.getByText("主助手摘要，不是原始事实")).toBeInTheDocument();
    expect(screen.getByText("版本 3")).toBeInTheDocument();
    expect(screen.getByText("验证低温配方")).toBeInTheDocument();
    expect(screen.getByText("盐浓度？")).toBeInTheDocument();
  });
});
