import { describe, expect, it } from "vitest";
import type { PendingConfirmation, SSEEvent } from "@sextans/api-client";
import { applyStreamEvent, emptyStreamState, mergePendingConfirmations, seedTeamBoardActivities } from "./stream";

function event(
  type: SSEEvent["type"],
  data: Record<string, unknown>,
  id = "1-0",
  cursor?: string,
): SSEEvent {
  return {
    schema_version: "1",
    id,
    type,
    session_id: "s1",
    data,
    created_at: "2026-01-01T00:00:00Z",
    ...(cursor ? { cursor } : {}),
  };
}

describe("collaborator event stream", () => {
  it("never disguises teammate replies, deltas, status or errors as the main assistant", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event("session.status", {
        tenant_id: "t1",
        run_id: "run-mate",
        status: "running",
        actor_kind: "teammate",
        actor_id: "teammate:tm1",
      }, "evt-1"),
    );
    expect(state.runState).toBe("idle");
    expect(state.messages).toEqual([]);

    state = applyStreamEvent(
      state,
      event("message.delta", { run_id: "run-mate", delta: "协作者分析" }, "evt-2"),
    );
    expect(state.streamingText).toBeNull();
    expect(state.collaboration.teammateStreaming["teammate:tm1"]).toBe("协作者分析");

    state = applyStreamEvent(
      state,
      event("message.completed", {
        run_id: "run-mate",
        actor_kind: "teammate",
        actor_id: "teammate:tm1",
        content: [{ type: "text", text: "协作者分析完成" }],
        status: "completed",
      }, "evt-3"),
    );
    expect(state.messages).toEqual([]);
    expect(state.streamingText).toBeNull();
    expect(state.collaboration.teammateStreaming["teammate:tm1"]).toBeUndefined();
    const reply = state.collaboration.activities.find(
      (item) => item.kind === "teammate" && item.title === "协作者回复",
    );
    expect(reply?.actorKind).toBe("teammate");
    expect(reply?.actorId).toBe("teammate:tm1");
    expect(reply?.detail).toContain("协作者分析完成");
    expect(reply?.raw.content).toBeDefined();

    state = applyStreamEvent(
      state,
      event("error", {
        run_id: "run-mate",
        actor_kind: "teammate",
        actor_id: "teammate:tm1",
        code: "TIMEOUT",
        message: "协作者超时",
      }, "evt-4"),
    );
    expect(state.error).toBeNull();
    expect(state.runState).toBe("idle");
    expect(state.collaboration.activities.some((item) => item.kind === "failure")).toBe(true);

    state = applyStreamEvent(
      state,
      event("run.completed", {
        run_id: "run-mate",
        actor_kind: "teammate",
        actor_id: "teammate:tm1",
        status: "completed",
      }, "evt-5"),
    );
    expect(state.runState).toBe("idle");
  });

  it("keeps the main assistant streaming text when a teammate event arrives", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event("message.delta", { run_id: "run-main", delta: "主助手输出" }, "evt-1"),
    );
    state = applyStreamEvent(
      state,
      event("message.delta", { run_id: "run-mate", delta: "协作者输出" }, "evt-2"),
    );
    expect(state.runState).toBe("idle");
    expect(state.collaboration.teammateStreaming["truthy"]).toBeUndefined();
    // Unknown run ids stay on the main stream until a teammate session.status maps them.
    expect(state.streamingText).toBe("主助手输出协作者输出");

    let mapped = applyStreamEvent(
      emptyStreamState,
      event("session.status", {
        run_id: "run-mate", status: "running", actor_kind: "teammate", actor_id: "teammate:tm2",
      }, "evt-10"),
    );
    mapped = applyStreamEvent(
      mapped,
      event("message.delta", { run_id: "run-mate", delta: "协作者输出" }, "evt-11"),
    );
    mapped = applyStreamEvent(
      mapped,
      event("message.delta", { run_id: "run-main", delta: "主助手输出" }, "evt-12"),
    );
    expect(mapped.collaboration.teammateStreaming["teammate:tm2"]).toBe("协作者输出");
    expect(mapped.streamingText).toBe("主助手输出");
  });
});

describe("event cursor ordering and version safety", () => {
  it("ignores stale and duplicate SSE cursors instead of overwriting newer output", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event("message.delta", { run_id: "r1", delta: "新" }, "evt-new", "10-0"),
    );
    state = applyStreamEvent(state, event("message.delta", { run_id: "r1", delta: "旧" }, "evt-old", "9-0"));
    expect(state.streamingText).toBe("新");
    state = applyStreamEvent(state, event("message.delta", { run_id: "r1", delta: "重复" }, "evt-new", "10-0"));
    expect(state.streamingText).toBe("新");
    state = applyStreamEvent(
      state,
      event("message.completed", { run_id: "r1", content: [{ type: "text", text: "新完成" }], status: "completed" }, "evt-done", "11-0"),
    );
    expect(state.messages).toHaveLength(1);
    expect(state.messages[0].content[0].text).toBe("新完成");
  });

  it("does not downgrade a restored confirmation version when the stream replays an older gate", () => {
    const restored: PendingConfirmation[] = [{
      confirmation_id: "conf-1",
      interrupt_id: "gate-1",
      run_id: "run-1",
      actor_kind: "teammate",
      actor_id: "teammate:tm1",
      version: 2,
      reviews: [{
        tool_call_id: "call-1",
        tool_name: "search_compounds",
        mcp_server: "compound",
        input: { query: "additive" },
        reason: "批量检索",
      }],
    }];
    let state = mergePendingConfirmations(
      { ...emptyStreamState, runState: "interrupted" },
      restored,
    );
    expect(state.pendingInterrupt?.interruptId).toBe("gate-1");
    expect(state.pendingInterrupt?.version).toBe(2);
    expect(state.pendingInterrupt?.actorKind).toBe("teammate");
    expect(state.runState).toBe("interrupted");

    state = applyStreamEvent(
      state,
      event("interrupt.requested", {
        tenant_id: "t1",
        run_id: "run-1",
        interrupt_id: "gate-1",
        version: 1,
        actor_kind: "teammate",
        actor_id: "teammate:tm1",
        reviews: [{
          tool_call_id: "call-1",
          tool_name: "search_compounds",
          mcp_server: "compound",
          input: { query: "旧参数" },
          reason: "旧原因",
        }],
      }, "evt-duplicate"),
    );
    expect(state.pendingInterrupt?.version).toBe(2);
    expect(state.pendingInterrupt?.reviews[0].input).toEqual({ query: "additive" });
    expect(state.pendingInterrupts).toHaveLength(1);
  });

  it("keeps the authoritative interrupted state while the gate projection is empty", () => {
    const state = mergePendingConfirmations({ ...emptyStreamState, runState: "interrupted" }, []);
    expect(state.pendingInterrupt).toBeNull();
    expect(state.runState).toBe("interrupted");
  });
});

describe("unified activity timeline", () => {
  it("records team task and collaborator messages with raw evidence, not as user or assistant", () => {
    const task = {
      id: "task-1", research_task_id: "s1", parent_task_id: null, title: "调查添加剂",
      detail: "对比三种成膜添加剂", creator_actor_id: "main", assignee_actor_id: "teammate:tm1",
      status: "ready", dependencies: [], result: null, blocked_reason: null, error: null,
      record_refs: [], version: 2, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
    };
    let state = applyStreamEvent(
      emptyStreamState,
      event("team.board.updated", { task, task_id: "task-1", tool_call_id: "call-1", tool_name: "create_team_task" }, "team-1"),
    );
    expect(state.messages).toEqual([]);
    expect(state.collaboration.activities).toHaveLength(1);
    expect(state.collaboration.activities[0].kind).toBe("team");
    expect(state.collaboration.activities[0].detail).toContain("调查添加剂");
    expect(state.collaboration.activities[0].raw.task).toBeDefined();

    state = applyStreamEvent(
      state,
      event("team.board.updated", {
        message: {
          id: "msg-1", research_task_id: "s1", task_id: "task-1",
          sender_actor_id: "teammate:tm1", recipient_actor_id: "main",
          content: "发现成膜添加剂 A 更稳定", causal_id: "cause-1", correlation_id: "task-1",
          record_refs: [], created_at: "2026-01-01T00:00:01Z",
        },
        message_id: "msg-1",
      }, "team-2"),
    );
    expect(state.messages).toEqual([]);
    const messageActivity = state.collaboration.activities.find((item) => item.id.includes("team-2"));
    expect(messageActivity?.kind).toBe("teammate");
    expect(messageActivity?.actorKind).toBe("teammate");
    expect(messageActivity?.actorId).toBe("teammate:tm1");
    expect(messageActivity?.detail).toContain("teammate:tm1 发给 主助手：发现成膜添加剂 A 更稳定");
  });

  it("records waiting, memory and cancellation activities with raw evidence", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event("operation.waiting", { run_id: "r1", operation_ids: ["op-1"] }, "evt-1"),
    );
    expect(state.runState).toBe("waiting");
    expect(state.collaboration.activities.some((item) => item.kind === "waiting")).toBe(true);

    state = applyStreamEvent(
      state,
      event("memory.card.written", {
        tenant_id: "t1",
        card: {
          card_id: "c1", tenant_id: "t1", session_id: "s1", key: "goal/main", version: 1,
          kind: "goal", value: "目标", refs: ["raw-1"], tags: [], pinned: true, state: "active",
          superseded_by: null, valid_to: null, idempotency_key: null, author_user_id: "u1",
          actor_kind: "main_assistant", actor_id: "main", actor_role: "member",
          content_sha256: "a".repeat(64), created_at: "2026-01-01T00:00:00Z",
          provenance: "agent_summary",
        },
        superseded_card_id: null,
      }, "evt-2"),
    );
    expect(state.collaboration.activities.some((item) => item.kind === "memory")).toBe(true);

    state = applyStreamEvent(
      state,
      event("run.completed", { run_id: "r1", status: "cancelled", actor_kind: "main_assistant", actor_id: "main" }, "evt-3"),
    );
    expect(state.collaboration.activities.some((item) => item.kind === "cancel")).toBe(true);
  });

  it("shows background operation failures in the unified stream without faking completion", () => {
    let state = applyStreamEvent(
      emptyStreamState,
      event("operation.waiting", { run_id: "r1", operation_ids: ["op-1"] }, "evt-1"),
    );
    state = applyStreamEvent(
      state,
      event("operation.completed", {
        operation_id: "op-1", tool_call_id: "call-1", tool_name: "compute_properties",
        correlation_id: "call-1", status: "failed", output: null,
        error: { message: "领域服务超时" },
      }, "evt-2"),
    );
    expect(state.error).toBeNull();
    const failure = state.collaboration.activities.find((item) => item.kind === "failure");
    expect(failure?.detail).toContain("领域服务超时");
    expect(state.reviews[0].status).toBe("error");
  });
});

describe("restoring team board into the unified stream", () => {
  it("rebuilds persisted team tasks and directed messages after refresh", () => {
    const state = seedTeamBoardActivities(emptyStreamState, {
      tasks: [{
        id: "task-1", research_task_id: "s1", parent_task_id: null, title: "调查添加剂",
        detail: "", creator_actor_id: "main", assignee_actor_id: "teammate:tm1",
        status: "completed", dependencies: [], result: "完成", blocked_reason: null, error: null,
        record_refs: [], version: 2, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:01Z",
      }],
      messages: [{
        id: "msg-1", research_task_id: "s1", task_id: "task-1", sender_actor_id: "teammate:tm1",
        recipient_actor_id: "main", content: "独立结论", causal_id: null, correlation_id: "task-1",
        record_refs: [], created_at: "2026-01-01T00:00:02Z",
      }],
    });
    expect(state.collaboration.activities).toHaveLength(2);
    expect(state.collaboration.activities[0]).toMatchObject({
      kind: "team", title: "团队任务更新", actorKind: "main_assistant",
    });
    expect(state.collaboration.activities[0].detail).toContain("调查添加剂：已完成，第 2 版");
    expect(state.collaboration.activities[1]).toMatchObject({
      kind: "teammate", title: "团队定向消息", actorKind: "teammate", actorId: "teammate:tm1",
    });
    expect(state.collaboration.activities[1].detail).toContain("teammate:tm1 发给 主助手：独立结论");
  });
});
