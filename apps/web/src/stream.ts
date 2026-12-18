import type { ContentBlock, Message, SSEEvent } from "@sextans/api-client";

export interface StreamState {
  messages: Message[];
  streamingText: string | null;
  error: string | null;
}

export const emptyStreamState: StreamState = {
  messages: [],
  streamingText: null,
  error: null,
};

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
