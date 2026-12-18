import { describe, expect, it } from "vitest";
import type { SSEEvent } from "@sextans/api-client";
import { applyStreamEvent, emptyStreamState, messageText } from "./stream";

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
