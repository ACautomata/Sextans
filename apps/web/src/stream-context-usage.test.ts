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

function usage(overrides: Record<string, unknown> = {}) {
  return {
    tokens: 12000,
    input_budget_tokens: 24000,
    trigger_fraction: 0.7,
    tail_fraction: 0.2,
    actor_kind: "main_assistant",
    actor_id: "main",
    ...overrides,
  };
}

describe("context.usage.updated stream events", () => {
  it("stores 上下文用量 together with 输入预算, 压缩阈值 and 保留比例", () => {
    const state = applyStreamEvent(
      emptyStreamState,
      event("context.usage.updated", usage()),
    );

    expect(state.contextUsage).toEqual({
      tokens: 12000,
      inputBudgetTokens: 24000,
      triggerFraction: 0.7,
      tailFraction: 0.2,
    });
  });

  it("replaces the stored usage with each newer reported value", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event("context.usage.updated", usage({ tokens: 8000 }), "1-0"),
    );
    state = applyStreamEvent(
      state,
      event(
        "context.usage.updated",
        usage({ tokens: 17000, trigger_fraction: 0.55, tail_fraction: 0.15 }),
        "1-1",
      ),
    );

    expect(state.contextUsage).toEqual({
      tokens: 17000,
      inputBudgetTokens: 24000,
      triggerFraction: 0.55,
      tailFraction: 0.15,
    });
  });

  it("ignores malformed usage payloads", () => {
    const malformed = [
      {},
      usage({ tokens: "many" }),
      usage({ tokens: -1 }),
      usage({ input_budget_tokens: 0 }),
      usage({ trigger_fraction: null }),
      usage({ tail_fraction: 0 }),
    ];
    let state = emptyStreamState;
    malformed.forEach((data, index) => {
      state = applyStreamEvent(state, event("context.usage.updated", data, `1-${index}`));
    });

    expect(state.contextUsage).toBeNull();
  });

  it("keeps the main assistant usage when a teammate reports its own context usage", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event("context.usage.updated", usage({ tokens: 12000 }), "1-0"),
    );
    state = applyStreamEvent(
      state,
      event(
        "context.usage.updated",
        usage({ tokens: 19000, actor_kind: "teammate", actor_id: "teammate:t1" }),
        "1-1",
      ),
    );

    expect(state.contextUsage?.tokens).toBe(12000);
  });

  it("replaces usage when a replayed frame reports a newer cursor", () => {
    const first = { ...event("context.usage.updated", usage({ tokens: 6000 }), "2-0"), cursor: "2-0" };
    const second = { ...event("context.usage.updated", usage({ tokens: 9000 }), "2-1"), cursor: "2-1" };
    let state = applyStreamEvent(emptyStreamState, first);
    state = applyStreamEvent(state, second, true);

    expect(state.contextUsage?.tokens).toBe(9000);
  });
});
