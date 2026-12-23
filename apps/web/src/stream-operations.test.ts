import { describe, expect, it } from "vitest";
import type { SSEEvent } from "@sextans/api-client";
import { applyStreamEvent, emptyStreamState } from "./stream";

function event(type: string, data: Record<string, unknown>, id = type): SSEEvent {
  return { id, type: type as SSEEvent["type"], schema_version: "1", session_id: "s1", data, created_at: "2026-01-01T00:00:00Z" };
}

describe("durable operation states", () => {
  it("shows operation acceptance and waiting without treating the run as idle", () => {
    let state = applyStreamEvent(emptyStreamState, event("operation.started", {
      operation_id: "op-1", tool_call_id: "call-1", tool_name: "compute_properties", correlation_id: "call-1",
    }));
    state = applyStreamEvent(state, event("operation.waiting", { operation_ids: ["op-1"], run_id: "run-1" }));
    expect(state.runState).toBe("waiting");
    expect(state.waitingOperationIds).toEqual(["op-1"]);
    expect(state.reviews[0].status).toBe("running");
  });

  it("replayed waiting and completion events do not clear a pending human confirmation", () => {
    let state = applyStreamEvent(emptyStreamState, event("interrupt.requested", {
      interrupt_id: "gate-1", run_id: "run-1", reviews: [],
    }));
    state = applyStreamEvent(state, event("operation.completed", {
      operation_id: "op-1", tool_call_id: "call-1", tool_name: "compute_properties",
      correlation_id: "call-1", status: "completed", output: { ok: true, value: 42 },
    }));
    expect(state.pendingInterrupt?.interruptId).toBe("gate-1");
    expect(state.runState).toBe("interrupted");
  });

  it("is idempotent across SSE reconnection and shows a failed operation", () => {
    const completed = event("operation.completed", {
      operation_id: "op-1", tool_call_id: "call-1", tool_name: "compute_properties",
      correlation_id: "call-1", status: "failed", output: null, error: { message: "核验失败" },
    });
    const waiting = { ...emptyStreamState, runState: "waiting" as const, waitingOperationIds: ["op-1"] };
    const once = applyStreamEvent(waiting, completed);
    const twice = applyStreamEvent(once, completed);
    expect(twice).toEqual(once);
    expect(twice.runState).toBe("running");
    expect(twice.reviews[0].status).toBe("error");
  });
});
