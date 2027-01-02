import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { MemoryCard, Session } from "@sextans/api-client";
import { ContextPanel } from "./components/ContextPanel";

const session: Session = {
  id: "s1", tenant_id: "t1", user_id: "u1", kind: "research_task",
  title: "低温配方", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", last_message_at: null,
};

function card(overrides: Partial<MemoryCard>): MemoryCard {
  return {
    card_id: "c1", tenant_id: "t1", session_id: "s1", key: "goal/main", version: 1,
    kind: "goal", value: "验证低温配方", refs: ["r1"], tags: ["配方"], pinned: true,
    state: "active", superseded_by: null, valid_to: null, idempotency_key: null,
    author_user_id: "u1", actor_kind: "main_assistant", actor_id: "main", actor_role: "member",
    content_sha256: "a".repeat(64), created_at: "2026-01-01T00:00:00Z", provenance: "agent_summary",
    ...overrides,
  };
}

describe("ContextPanel memory cards", () => {
  it("separates pinned cards from unpinned cards and marks them as agent summaries", () => {
    render(
      <ContextPanel
        session={session}
        messages={[]}
        memoryCards={[
          card({}),
          card({
            card_id: "c2", key: "note/research", kind: "note", value: "盐浓度待核验",
            pinned: false, tags: ["核验"], refs: ["r8"], version: 2,
          }),
        ]}
      />,
    );
    const pinned = screen.getByRole("region", { name: "置顶记忆卡片" });
    expect(within(pinned).getByText("goal/main")).toBeInTheDocument();
    expect(within(pinned).getByText("验证低温配方")).toBeInTheDocument();
    expect(within(pinned).getByText("版本 1")).toBeInTheDocument();
    expect(within(pinned).getByText("Agent 摘要")).toBeInTheDocument();
    expect(within(pinned).getByText("标签：配方")).toBeInTheDocument();
    expect(within(pinned).getByRole("link", { name: "原始事实 #1" })).toHaveAttribute(
      "href",
      "/api/sessions/s1/raw-records/r1",
    );
    const unpinned = screen.getByRole("region", { name: "未置顶记忆卡片" });
    expect(within(unpinned).queryByText("goal/main")).not.toBeInTheDocument();
    expect(within(unpinned).getByText("note/research")).toBeInTheDocument();
    expect(within(unpinned).getByText("盐浓度待核验")).toBeInTheDocument();
    expect(within(unpinned).getByText("版本 2")).toBeInTheDocument();
    expect(within(unpinned).getByText("标签：核验")).toBeInTheDocument();
    expect(within(unpinned).getByRole("link", { name: "原始事实 #1" })).toHaveAttribute(
      "href",
      "/api/sessions/s1/raw-records/r8",
    );
  });

  it("shows owner provenance on a memory card", () => {
    render(<ContextPanel session={session} messages={[]} memoryCards={[card({})]} />);
    expect(screen.getByText("主助手 main")).toBeInTheDocument();
  });

  it("shows an empty state and an unavailable state", () => {
    const { rerender } = render(<ContextPanel session={session} messages={[]} memoryCards={[]} />);
    expect(screen.getByText("暂无记忆卡片")).toBeInTheDocument();
    rerender(<ContextPanel session={session} messages={[]} memoryCardsError="记忆卡片暂不可用" />);
    expect(screen.getByText("记忆卡片暂不可用")).toBeInTheDocument();
  });
});
