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
});
