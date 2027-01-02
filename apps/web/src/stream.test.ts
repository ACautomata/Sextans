import { describe, expect, it } from "vitest";
import type { SSEEvent } from "@sextans/api-client";
import { applyStreamEvent, applyTeamBoardEvent, emptyStreamState, messageText } from "./stream";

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

function memoryCard(overrides: Record<string, unknown> = {}) {
  return {
    card_id: "c1", tenant_id: "t1", session_id: "s1", key: "goal/main", version: 1,
    kind: "goal", value: "目标", refs: ["raw-1"], tags: [], pinned: true,
    state: "active", superseded_by: null, valid_to: null, idempotency_key: null,
    author_user_id: "u1", actor_kind: "main_assistant", actor_id: "main", actor_role: "member",
    content_sha256: "a".repeat(64), created_at: "2026-01-01T00:00:00Z", provenance: "agent_summary",
    ...overrides,
  };
}

function reviewData(decision: "allow" | "escalate" | "deny", reason = "理由") {
  return {
    tenant_id: "t1",
    tool_call_id: "call-1",
    tool_name: "search_compounds",
    mcp_server: "compound",
    input: { query: "成膜添加剂" },
    decision,
    reason,
    rule: "classifier",
    review_mode: "auto",
  };
}

describe("applyStreamEvent", () => {
  it("accumulates deltas and finalizes the assistant message", () => {
    let state = applyStreamEvent(emptyStreamState, event("message.delta", { delta: "你" }));
    state = applyStreamEvent(state, event("message.delta", { delta: "好" }, "1-1"));
    expect(state.streamingText).toBe("你好");

    state = applyStreamEvent(
      state,
      event("message.completed", { content: [{ type: "text", text: "你好" }] }, "1-2"),
    );
    expect(state.streamingText).toBeNull();
    expect(state.messages).toHaveLength(1);
    expect(state.messages[0].role).toBe("assistant");
    expect(messageText(state.messages[0])).toBe("你好");
  });

  it("surfaces error events", () => {
    const state = applyStreamEvent(
      emptyStreamState,
      event("error", { message: "回复生成失败" }),
    );
    expect(state.error).toBe("回复生成失败");
  });

  it("localizes rate limited error events", () => {
    const state = applyStreamEvent(
      emptyStreamState,
      event("error", { code: "RATE_LIMITED", message: "too many requests" }),
    );
    expect(state.error).toBe("操作过于频繁，请稍后再试");
  });

  it("localizes standalone completion failures and scopes duplicates to the actor and run", () => {
    const error = { code: "RUNTIME_CAPACITY_EXCEEDED", message: "too many concurrent runs" };
    const teammate = { actor_kind: "teammate", actor_id: "teammate:one", run_id: "r1" };
    let state = applyStreamEvent(emptyStreamState, event("error", { ...teammate, ...error }));
    state = applyStreamEvent(state, event("session.status", { ...teammate, status: "idle" }, "1-1"));
    state = applyStreamEvent(state, event("run.completed", { ...teammate, status: "error", error }, "1-2"));
    state = applyStreamEvent(state, event("run.completed", {
      actor_kind: "main_assistant", actor_id: "main", run_id: "r1", status: "error", error,
    }, "1-3"));
    state = applyStreamEvent(state, event("run.completed", {
      ...teammate, run_id: "r2", status: "error", error,
    }, "1-4"));
    const failures = state.collaboration.activities.filter((item) => item.kind === "failure");
    expect(failures.map((item) => item.actorId)).toEqual(["teammate:one", "main", "teammate:one"]);
    expect(failures.every((item) => item.detail === "系统繁忙，运行容量已满，请稍后查看任务状态")).toBe(true);
  });

  it("records review decisions and tool call progress", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event("review.decided", reviewData("allow", "常规查询")),
    );
    expect(state.reviews).toHaveLength(1);
    expect(state.reviews[0].decision).toBe("allow");
    expect(state.reviews[0].status).toBe("reviewed");

    state = applyStreamEvent(
      state,
      event(
        "tool_call.started",
        {
          tenant_id: "t1",
          tool_call_id: "call-1",
          tool_name: "search_compounds",
          mcp_server: "compound",
          input: { query: "成膜添加剂", top_k: 3 },
          review_result: "allow",
        },
        "1-1",
      ),
    );
    expect(state.reviews[0].status).toBe("running");
    expect(state.reviews[0].input).toEqual({ query: "成膜添加剂", top_k: 3 });

    state = applyStreamEvent(
      state,
      event(
        "tool_call.completed",
        {
          tenant_id: "t1",
          tool_call_id: "call-1",
          tool_name: "search_compounds",
          status: "success",
          output: { ok: true, items: [] },
          error: null,
          duration_ms: 12,
          review_result: "allow",
        },
        "1-2",
      ),
    );
    expect(state.reviews[0].status).toBe("success");
    expect(state.reviews[0].output).toEqual({ ok: true, items: [] });
    expect(state.reviews[0].durationMs).toBe(12);
  });

  it("derives the service name from the tool name when tool_call.started was missed", () => {
    const state = applyStreamEvent(
      emptyStreamState,
      event(
        "tool_call.completed",
        {
          tenant_id: "t1",
          tool_call_id: "call-9",
          tool_name: "search_compounds",
          status: "success",
          output: { ok: true, items: [] },
          error: null,
          duration_ms: 8,
          review_result: "allow",
        },
        "1-9",
      ),
    );
    expect(state.reviews[0].mcpServer).toBe("compound");
  });

  it("marks denied reviews as errors", () => {
    const state = applyStreamEvent(
      emptyStreamState,
      event("review.decided", reviewData("deny", "超出范围")),
    );
    expect(state.reviews[0].status).toBe("error");
  });

  it("tracks pending interrupt and resolves it with the human decision", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event("review.decided", reviewData("escalate", "批量检索需您确认")),
    );
    state = applyStreamEvent(
      state,
      event(
        "interrupt.requested",
        {
          tenant_id: "t1",
          run_id: "run-1",
          interrupt_id: "gate-1",
          reviews: [
            {
              tool_call_id: "call-1",
              tool_name: "search_compounds",
              mcp_server: "compound",
              input: { query: "成膜添加剂" },
              reason: "批量检索需您确认",
            },
          ],
        },
        "1-1",
      ),
    );
    expect(state.pendingInterrupt?.interruptId).toBe("gate-1");
    expect(state.pendingInterrupt?.reviews[0].tool_name).toBe("search_compounds");

    state = applyStreamEvent(
      state,
      event(
        "interrupt.resolved",
        {
          tenant_id: "t1",
          interrupt_id: "gate-1",
          action: "confirm",
          decisions: [reviewData("allow", "用户已确认")],
        },
        "1-2",
      ),
    );
    expect(state.pendingInterrupt).toBeNull();
    expect(state.lastResolvedInterrupt).toEqual({ interruptId: "gate-1", action: "confirm" });
    expect(state.reviews[0].decision).toBe("allow");
    expect(state.reviews[0].reason).toBe("用户已确认");
  });
});

describe("run lifecycle events", () => {
  it("tracks session.status and run.completed", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event("session.status", { tenant_id: "t1", run_id: "r1", status: "running" }),
    );
    expect(state.runState).toBe("running");
    state = applyStreamEvent(
      state,
      event("session.status", { tenant_id: "t1", run_id: "r1", status: "interrupted" }, "1-1"),
    );
    expect(state.runState).toBe("interrupted");
    state = applyStreamEvent(
      state,
      event("session.status", { tenant_id: "t1", run_id: "r1", status: "idle" }, "1-2"),
    );
    expect(state.runState).toBe("idle");
    state = applyStreamEvent(state, event("run.completed", { run_id: "r1" }, "1-3"));
    expect(state.runState).toBe("idle");
  });

  it("persists cancelled messages with status and dedupes replayed completions", () => {
    let state = applyStreamEvent(emptyStreamState, event("message.delta", { delta: "部分" }));
    state = applyStreamEvent(
      state,
      event(
        "message.completed",
        { content: [{ type: "text", text: "部分" }], status: "cancelled" },
        "evt-1",
      ),
    );
    expect(state.streamingText).toBeNull();
    expect(state.messages).toHaveLength(1);
    expect(state.messages[0].status).toBe("cancelled");
    expect(state.messages[0].event_id).toBe("evt-1");

    const replayed = applyStreamEvent(
      state,
      event(
        "message.completed",
        { content: [{ type: "text", text: "部分" }], status: "cancelled" },
        "evt-1",
      ),
    );
    expect(replayed.messages).toHaveLength(1);
  });

  it("returns to idle and clears partial output on error", () => {
    let state = applyStreamEvent(emptyStreamState, event("message.delta", { delta: "半句" }));
    state = applyStreamEvent(
      state,
      event("error", { message: "回复生成超时，请重试", code: "TIMEOUT" }, "1-1"),
    );
    expect(state.error).toBe("回复生成超时，请重试");
    expect(state.streamingText).toBeNull();
    expect(state.runState).toBe("idle");
  });

  it("marks the session interrupted on interrupt.requested and running after resolution", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event(
        "interrupt.requested",
        { tenant_id: "t1", run_id: "r1", interrupt_id: "gate-1", reviews: [] },
        "1-0",
      ),
    );
    expect(state.runState).toBe("interrupted");
    state = applyStreamEvent(
      state,
      event(
        "interrupt.resolved",
        { tenant_id: "t1", interrupt_id: "gate-1", action: "confirm", decisions: [] },
        "1-1",
      ),
    );
    expect(state.runState).toBe("running");
  });
});

describe("memory card replay", () => {
  it("applies a written card once and replaces the same key with the newer version", () => {
    const first = event("memory.card.written", {
      tenant_id: "t1", card: memoryCard(), superseded_card_id: null,
    });
    const second = event("memory.card.written", {
      tenant_id: "t1",
      card: memoryCard({ card_id: "c2", version: 2, value: "第二版目标" }),
      superseded_card_id: "c1",
    }, "1-1");
    let state = applyStreamEvent(emptyStreamState, first);
    state = applyStreamEvent(state, first);
    expect(state.memoryCards).toHaveLength(1);
    state = applyStreamEvent(state, second);
    state = applyStreamEvent(state, second);
    expect(state.memoryCards).toHaveLength(1);
    expect(state.memoryCards[0]).toMatchObject({ card_id: "c2", key: "goal/main", version: 2, value: "第二版目标" });
    expect(state.collaboration.activities.some((item) => item.kind === "memory")).toBe(true);
  });

  it("removes a forgotten card and records a tombstoned event", () => {
    let state = applyStreamEvent(emptyStreamState, event("memory.card.written", {
      tenant_id: "t1", card: memoryCard(), superseded_card_id: null,
    }));
    expect(state.memoryCards).toHaveLength(1);
    state = applyStreamEvent(state, event("memory.card.tombstoned", {
      tenant_id: "t1",
      card: memoryCard({
        card_id: "c2", version: 2, state: "tombstoned", value: null, pinned: false, tags: [],
      }),
      forgotten_card_id: "c1",
    }, "1-1"));
    expect(state.memoryCards).toHaveLength(0);
    expect(state.collaboration.activities.some((item) => item.title === "记忆卡片已遗忘")).toBe(true);
  });

  it("keeps pinned cards before unpinned cards", () => {
    let state = applyStreamEvent(emptyStreamState, event("memory.card.written", {
      tenant_id: "t1",
      card: memoryCard({ card_id: "c1", key: "note/a", kind: "note", pinned: false }),
    }));
    state = applyStreamEvent(state, event("memory.card.written", {
      tenant_id: "t1",
      card: memoryCard({ card_id: "c2", key: "goal/main", kind: "goal", pinned: true }),
    }, "1-1"));
    expect(state.memoryCards.map((card) => card.key)).toEqual(["goal/main", "note/a"]);
  });
});

describe("team board replay", () => {
  it("does not regress a completed task when an older event is replayed", () => {
    const pending = { id: "task-1", version: 2, status: "ready", title: "调查" };
    const completed = { ...pending, version: 3, status: "completed" };
    const tasks = applyTeamBoardEvent([pending], { data: { task: completed } });
    expect(applyTeamBoardEvent(tasks, { data: { task: pending } })).toEqual([completed]);
  });
});

describe("parallel collaborator gates", () => {
  it("does not claim or release the main run for a teammate decision", () => {
    const waiting = { ...emptyStreamState, runState: "waiting" as const, waitingOperationIds: ["op1"] };
    let state = applyStreamEvent(waiting, event("interrupt.requested", {
      run_id: "mate-run", interrupt_id: "gate-a", actor_kind: "teammate", actor_id: "teammate:a",
    }, "1-1"));
    expect(state.runState).toBe("waiting");
    state = applyStreamEvent(state, event("interrupt.resolved", {
      interrupt_id: "gate-a", action: "reject",
    }, "1-2"));
    expect(state.runState).toBe("waiting");
    expect(state.pendingInterrupts).toHaveLength(0);
    expect(state.waitingOperationIds).toEqual(["op1"]);
  });

  it("cannot unlock a pending main confirmation via unrelated completion or status", () => {
    let state = applyStreamEvent(emptyStreamState, event("interrupt.requested", {
      run_id: "main-run", interrupt_id: "gate-main", actor_kind: "main_assistant",
    }, "1-1"));
    state = applyStreamEvent(state, event("session.status", { run_id: "older-run", status: "idle" }, "1-2"));
    expect(state.runState).toBe("interrupted");
    state = applyStreamEvent(state, event("error", { run_id: "older-run" }, "1-3"));
    expect(state.runState).toBe("interrupted");
    expect(state.pendingInterrupt?.interruptId).toBe("gate-main");
  });

  it("keeps a teammate confirmation while another actor completes", () => {
    const pending = {
      tenant_id: "t1", run_id: "run-a", interrupt_id: "gate-a",
      actor_kind: "teammate", actor_id: "teammate:a", user_id: "u1",
      reviews: [reviewData("escalate", "危险操作")],
    };
    let state = applyStreamEvent(emptyStreamState, event("interrupt.requested", pending, "1-1"));
    state = applyStreamEvent(state, event("run.completed", {
      run_id: "run-b", status: "completed", actor_kind: "teammate", actor_id: "teammate:b",
    }, "1-2"));
    expect(state.pendingInterrupt?.actorId).toBe("teammate:a");
    expect(state.pendingInterrupts).toHaveLength(1);
    expect(state.runState).toBe("idle");
    state = applyStreamEvent(state, event("interrupt.requested", {
      ...pending, run_id: "run-main", interrupt_id: "gate-main",
      actor_kind: "main_assistant", actor_id: "main",
    }, "1-3"));
    expect(state.pendingInterrupts).toHaveLength(2);
    state = applyStreamEvent(state, event("interrupt.resolved", {
      tenant_id: "t1", interrupt_id: "gate-a", action: "reject", decisions: [],
    }, "1-4"));
    expect(state.pendingInterrupt?.interruptId).toBe("gate-main");
    expect(state.pendingInterrupts).toHaveLength(1);
    expect(state.runState).toBe("interrupted");
  });
});

describe("MCP declaration suggestions", () => {
  it("deduplicates replay and applies accepted and ignored agent decisions", () => {
    const suggestionId = crypto.randomUUID();
    const suggested = event("memory.card.suggested", {
      event_id: `declaration:${suggestionId}:call-1`,
      suggestion_id: suggestionId, state: "pending", reason: "保留原始依据",
      tags: ["properties"], raw_record_refs: ["raw-tool-result"],
      operation: { tool_name: "compute_properties", tool_call_id: "call-1" },
    });
    let state = applyStreamEvent(emptyStreamState, suggested);
    state = applyStreamEvent(state, suggested);
    expect(state.declarations).toHaveLength(1);
    expect(state.declarations[0].state).toBe("pending");
    expect(state.memoryCards).toHaveLength(0);

    state = applyStreamEvent(state, event("memory.card.decided", {
      event_id: `decision:${suggestionId}`, suggestion_id: suggestionId,
      state: "accepted", operation: { tool_name: "memory_write" },
    }));
    expect(state.declarations[0].state).toBe("accepted");
    state = applyStreamEvent(emptyStreamState, suggested);
    state = applyStreamEvent(state, event("memory.card.decided", {
      event_id: `decision:${suggestionId}`, suggestion_id: suggestionId,
      state: "ignored", operation: { tool_name: "memory_index_ignore" },
    }));
    expect(state.declarations[0].state).toBe("ignored");
  });
});
