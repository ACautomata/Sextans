import type { Message } from "@sextans/api-client";
import { messageText } from "../stream";
import { AssistantReply, SystemNote, UserInstructionBlock } from "./message-elements";

export function MessageStream({
  messages,
  streamingText,
  error,
}: {
  messages: Message[];
  streamingText: string | null;
  error: string | null;
}) {
  const empty = messages.length === 0 && streamingText === null && !error;
  return (
    <section className="message-stream" aria-label="消息流">
      {empty && <p className="empty">描述你的研发目标，助手将自动推进并产出结果。</p>}
      {messages.map((message) => {
        const text = messageText(message);
        if (message.role === "user") {
          return <UserInstructionBlock key={message.id}>{text}</UserInstructionBlock>;
        }
        if (message.role === "assistant") {
          return <AssistantReply key={message.id}>{text}</AssistantReply>;
        }
        return <SystemNote key={message.id}>{text}</SystemNote>;
      })}
      {streamingText !== null && (
        <AssistantReply streaming>{streamingText || "…"}</AssistantReply>
      )}
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
    </section>
  );
}
