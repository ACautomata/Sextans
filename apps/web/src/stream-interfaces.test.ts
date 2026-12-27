import { describe, expect, it } from "vitest";
import type { SSEEvent } from "@sextans/api-client";
import { applyStreamEvent, emptyStreamState } from "./stream";
import { interfacesFromArchive, mergeInterfaces } from "./generative-ui/archive";
import type { RawArchiveRecord } from "@sextans/api-client";

const DESCRIPTOR = {
  schema_version: "sextans.interface.v1",
  kind: "openui_lang",
  library: "@openuidev/intelligent-ui-library",
  library_version: "0.0.7",
  program: 'root = Col([Text("候选 A")])',
};

function event(
  type: SSEEvent["type"],
  data: Record<string, unknown>,
  id = "1-0",
): SSEEvent {
  return {
    schema_version: "1",
    id,
    type,
    session_id: "s1",
    data,
    created_at: "2026-01-01T00:00:00Z",
    cursor: id,
  };
}

function interfaceEvent(overrides: Record<string, unknown> = {}, id = "5-0"): SSEEvent {
  return event(
    "interface.generated",
    {
      tenant_id: "t1",
      interface_id: "call-1",
      tool_call_id: "call-1",
      descriptor: DESCRIPTOR,
      decision: "allow",
      reason: "界面描述符合受控组件与确定性要求",
      rule: "presentation_rules",
      code: null,
      ...overrides,
    },
    id,
  );
}

function archiveRecord(overrides: Record<string, unknown> = {}): RawArchiveRecord {
  return {
    id: "r1",
    tenant_id: "t1",
    session_id: "s1",
    user_id: "u1",
    run_id: "run-1",
    sequence: 1,
    actor_kind: "main_assistant",
    actor_id: "main",
    role: "assistant",
    kind: "tool.result",
    payload: {
      tool_call_id: "call-1",
      tool_name: "generate_interface",
      status: "success",
      output: {
        ok: true,
        interface_id: "call-1",
        schema_version: "1",
        descriptor: DESCRIPTOR,
        presentation: {
          decision: "allow",
          reason: "界面描述符合受控组件与确定性要求",
          rule: "presentation_rules",
          code: null,
        },
      },
    },
    payload_text: "{}",
    sha256: "a".repeat(64),
    source: "raw_runtime",
    integrity: "complete",
    integrity_verified: true,
    history_completeness: "complete",
    correlation_id: "call-1",
    causation_id: null,
    references: [],
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  } as RawArchiveRecord;
}

describe("stream interfaces", () => {
  it("stores interface.generated events and keeps them while replaying", () => {
    const state = applyStreamEvent(emptyStreamState, interfaceEvent());
    expect(state.interfaces).toHaveLength(1);
    expect(state.interfaces[0]).toMatchObject({
      interfaceId: "call-1",
      toolCallId: "call-1",
      decision: "allow",
      descriptor: DESCRIPTOR,
    });

    const replayed = applyStreamEvent(state, interfaceEvent({ decision: "downgrade", reason: "降级说明" }, "5-1"));
    expect(replayed.interfaces).toHaveLength(1);
    expect(replayed.interfaces[0].decision).toBe("downgrade");
    expect(replayed.interfaces[0].reason).toBe("降级说明");
  });

  it("applies interface.generated even when covered by message history", () => {
    const state = applyStreamEvent(emptyStreamState, interfaceEvent({}, "2-0"), true);
    expect(state.interfaces).toHaveLength(1);
  });

  it("ignores malformed interface events without failing the stream", () => {
    const state = applyStreamEvent(
      emptyStreamState,
      interfaceEvent({ descriptor: {}, decision: "allow" }, "6-0"),
    );
    expect(state.interfaces).toHaveLength(0);
  });

  it("derives interfaces from archived successful tool results for refresh recovery", () => {
    const records = [
      archiveRecord({ id: "r0", kind: "tool.call", payload: { tool_call_id: "call-0" } }),
      archiveRecord(),
      archiveRecord({ id: "r2", payload: { tool_name: "generate_interface", status: "denied" } }),
      archiveRecord({ id: "r3", payload: { tool_name: "search_compounds", status: "success" } }),
    ];
    const interfaces = interfacesFromArchive(records);
    expect(interfaces).toHaveLength(1);
    expect(interfaces[0]).toMatchObject({ interfaceId: "call-1", decision: "allow" });
    expect(interfaces[0].descriptor.program).toBe(DESCRIPTOR.program);
    expect(interfacesFromArchive(null)).toEqual([]);
  });

  it("preserves the display surface across archive recovery and defaults old records to message", () => {
    const withSurface = {
      ...archiveRecord({
        payload: {
          tool_call_id: "call-1",
          tool_name: "generate_interface",
          status: "success",
          output: {
            ok: true,
            interface_id: "call-1",
            schema_version: "1",
            descriptor: { ...DESCRIPTOR, surface: "team_board" },
            presentation: { decision: "allow", reason: "符合要求", rule: "presentation_rules" },
          },
        },
      }),
    };
    const interfaces = interfacesFromArchive([withSurface]);
    expect(interfaces[0].descriptor.surface).toBe("team_board");
    const legacy = interfacesFromArchive([archiveRecord()]);
    expect(legacy[0].descriptor.surface).toBe("message");
  });

  it("merges live events over archive records without duplicates", () => {
    const archived = interfacesFromArchive([archiveRecord()]);
    const live = [
      {
        interfaceId: "call-1",
        toolCallId: "call-1",
        descriptor: DESCRIPTOR,
        decision: "downgrade" as const,
        reason: "最新降级说明",
      },
    ];
    const merged = mergeInterfaces(live, archived);
    expect(merged).toHaveLength(1);
    expect(merged[0].decision).toBe("downgrade");
    expect(merged[0].reason).toBe("最新降级说明");
  });
});
