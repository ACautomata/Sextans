// Only one action from generated interfaces is forwarded: 继续提问
// (@ToAssistant → continue_conversation). Everything else (open_url, custom
// actions, mutations) is ignored here.
import { FREE_VIEW_CONTINUE_MAX_CHARS } from "./policy";

export const CONTINUE_CONVERSATION_ACTION = "continue_conversation";

export function continueAskingFromAction(event: unknown): string | null {
  if (!event || typeof event !== "object") return null;
  const candidate = event as { type?: unknown; humanFriendlyMessage?: unknown };
  if (candidate.type !== CONTINUE_CONVERSATION_ACTION) return null;
  if (typeof candidate.humanFriendlyMessage !== "string") return null;
  const text = candidate.humanFriendlyMessage.trim();
  if (!text || text.length > FREE_VIEW_CONTINUE_MAX_CHARS) return null;
  return text;
}
