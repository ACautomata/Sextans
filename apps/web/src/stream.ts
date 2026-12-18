import type {
  ContentBlock,
  InterruptAction,
  InterruptRequestedData,
  InterruptResolvedData,
  Message,
  PendingReviewItem,
  ReviewDecision,
  ReviewDecisionData,
  ReviewMode,
  SSEEvent,
  ToolCallCompletedData,
  ToolCallStartedData,
} from "@sextans/api-client";
import { mcpServerForTool } from "./toolNames";

export interface ReviewRecord {
  toolCallId: string;
  toolName: string;
  mcpServer: string;
  input: Record<string, unknown>;
  decision: ReviewDecision;
  reason: string;
  rule: string;
  reviewMode: ReviewMode;
  status: "reviewed" | "running" | "success" | "error";
  output?: unknown;
  error?: unknown;
  durationMs?: number;
}

export interface PendingInterrupt {
  interruptId: string;
  runId: string;
  reviews: PendingReviewItem[];
}

export interface ResolvedInterrupt {
  interruptId: string;
  action: InterruptAction;
}

export interface StreamState {
  messages: Message[];
  streamingText: string | null;
  error: string | null;
  reviews: ReviewRecord[];
  pendingInterrupt: PendingInterrupt | null;
  lastResolvedInterrupt: ResolvedInterrupt | null;
}

export const emptyStreamState: StreamState = {
  messages: [],
  streamingText: null,
  error: null,
  reviews: [],
  pendingInterrupt: null,
  lastResolvedInterrupt: null,
};

function upsertReview(reviews: ReviewRecord[], next: ReviewRecord): ReviewRecord[] {
  const index = reviews.findIndex((item) => item.toolCallId === next.toolCallId);
  if (index === -1) return [...reviews, next];
  return reviews.map((item, i) => (i === index ? { ...item, ...next } : item));
}

function reviewFromDecision(data: ReviewDecisionData): ReviewRecord {
  return {
    toolCallId: data.tool_call_id,
    toolName: data.tool_name,
    mcpServer: data.mcp_server,
    input: data.input ?? {},
    decision: data.decision,
    reason: data.reason,
    rule: data.rule,
    reviewMode: data.review_mode,
    status: data.decision === "deny" ? "error" : "reviewed",
  };
}

function applyReviewDecided(state: StreamState, data: ReviewDecisionData): StreamState {
  return { ...state, reviews: upsertReview(state.reviews, reviewFromDecision(data)) };
}

function applyToolCallStarted(state: StreamState, data: ToolCallStartedData): StreamState {
  const existing = state.reviews.find((item) => item.toolCallId === data.tool_call_id);
  const next: ReviewRecord = {
    toolCallId: data.tool_call_id,
    toolName: data.tool_name,
    mcpServer: data.mcp_server,
    input: data.input ?? {},
    decision: existing?.decision ?? data.review_result,
    reason: existing?.reason ?? "",
    rule: existing?.rule ?? "",
    reviewMode: existing?.reviewMode ?? "auto",
    status: "running",
  };
  return { ...state, reviews: upsertReview(state.reviews, next) };
}

function applyToolCallCompleted(state: StreamState, data: ToolCallCompletedData): StreamState {
  const existing = state.reviews.find((item) => item.toolCallId === data.tool_call_id);
  const next: ReviewRecord = {
    toolCallId: data.tool_call_id,
    toolName: data.tool_name,
    mcpServer: existing?.mcpServer ?? mcpServerForTool(data.tool_name),
    input: existing?.input ?? {},
    decision: existing?.decision ?? data.review_result,
    reason: existing?.reason ?? "",
    rule: existing?.rule ?? "",
    reviewMode: existing?.reviewMode ?? "auto",
    status: data.status === "success" ? "success" : "error",
    output: data.output,
    error: data.error,
    durationMs: data.duration_ms,
  };
  return { ...state, reviews: upsertReview(state.reviews, next) };
}

function applyInterruptRequested(state: StreamState, data: InterruptRequestedData): StreamState {
  return {
    ...state,
    pendingInterrupt: {
      interruptId: data.interrupt_id,
      runId: data.run_id,
      reviews: data.reviews ?? [],
    },
  };
}

function applyInterruptResolved(state: StreamState, data: InterruptResolvedData): StreamState {
  let reviews = state.reviews;
  for (const decision of data.decisions ?? []) {
    reviews = upsertReview(reviews, {
      ...reviewFromDecision(decision),
      status: decision.decision === "deny" ? "error" : "reviewed",
    });
  }
  const pendingInterrupt =
    state.pendingInterrupt?.interruptId === data.interrupt_id ? null : state.pendingInterrupt;
  return {
    ...state,
    reviews,
    pendingInterrupt,
    lastResolvedInterrupt: { interruptId: data.interrupt_id, action: data.action },
  };
}

export function applyStreamEvent(state: StreamState, event: SSEEvent): StreamState {
  switch (event.type) {
    case "message.delta": {
      const delta = typeof event.data.delta === "string" ? event.data.delta : "";
      return { ...state, streamingText: (state.streamingText ?? "") + delta, error: null };
    }
    case "message.completed": {
      const blocks = Array.isArray(event.data.content)
        ? (event.data.content as ContentBlock[])
        : [];
      const last = state.messages[state.messages.length - 1];
      const message: Message = {
        id: `stream-${event.id}`,
        session_id: event.session_id,
        seq: last ? last.seq + 1 : 1,
        role: "assistant",
        content: blocks,
        artifact_refs: [],
        skill_activations: [],
        created_at: event.created_at,
      };
      return {
        ...state,
        messages: [...state.messages, message],
        streamingText: null,
        error: null,
      };
    }
    case "review.decided":
      return applyReviewDecided(state, event.data as unknown as ReviewDecisionData);
    case "tool_call.started":
      return applyToolCallStarted(state, event.data as unknown as ToolCallStartedData);
    case "tool_call.completed":
      return applyToolCallCompleted(state, event.data as unknown as ToolCallCompletedData);
    case "interrupt.requested":
      return applyInterruptRequested(state, event.data as unknown as InterruptRequestedData);
    case "interrupt.resolved":
      return applyInterruptResolved(state, event.data as unknown as InterruptResolvedData);
    case "error": {
      const message =
        typeof event.data.message === "string" ? event.data.message : "回复生成失败";
      return { ...state, streamingText: null, error: message };
    }
    default:
      return state;
  }
}

export function messageText(message: Message): string {
  return message.content.map((block) => block.text).join("");
}
