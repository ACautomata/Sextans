import { useCallback, useEffect, useRef, useState } from "react";
import { ApiClient, ApiError, type Message, type Session, type User } from "@sextans/api-client";
import { applyStreamEvent, emptyStreamState, messageText, type StreamState } from "../stream";

const STAGE_LABELS: Record<string, string> = {
  molecule: "分子筛查",
  formulation: "配方筛查",
  material: "实验材料编写",
};

export function Workspace({ api, user, onLogout }: { api: ApiClient; user: User; onLogout: () => void }) {
  const [sessions, setSessions] = useState<Session[]>([]);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [stream, setStream] = useState<StreamState>(emptyStreamState);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const sourceRef = useRef<EventSource | null>(null);

  const closeStream = useCallback(() => {
    sourceRef.current?.close();
    sourceRef.current = null;
  }, []);

  const selectSession = useCallback(
    async (sessionId: string) => {
      closeStream();
      setActiveId(sessionId);
      setError(null);
      setStream(emptyStreamState);
      try {
        const messages = await api.listMessages(sessionId);
        setStream({ messages, streamingText: null, error: null });
      } catch {
        setError("无法加载历史消息");
        return;
      }
      const source = api.openEventStream(sessionId, (event) => {
        setStream((current) => applyStreamEvent(current, event));
      });
      source.onerror = () => {
        // EventSource reconnects automatically with Last-Event-ID.
      };
      sourceRef.current = source;
    },
    [api, closeStream],
  );

  useEffect(() => {
    api
      .listSessions()
      .then((list) => {
        setSessions(list);
        if (list.length > 0) void selectSession(list[0].id);
      })
      .catch(() => setError("无法加载会话列表"));
  }, [api, selectSession]);

  useEffect(() => closeStream, [closeStream]);

  async function createSession() {
    setError(null);
    try {
      const session = await api.createSession({ stage: "molecule" });
      setSessions((current) => [session, ...current]);
      await selectSession(session.id);
    } catch {
      setError("创建会话失败");
    }
  }

  async function sendMessage(event: React.FormEvent) {
    event.preventDefault();
    const text = input.trim();
    if (!activeId || !text || sending) return;
    setSending(true);
    setError(null);
    const tempId = `temp-${Date.now()}`;
    const optimistic: Message = {
      id: tempId,
      session_id: activeId,
      seq: (stream.messages[stream.messages.length - 1]?.seq ?? 0) + 1,
      role: "user",
      content: [{ type: "text", text }],
      artifact_refs: [],
      skill_activations: [],
      created_at: new Date().toISOString(),
    };
    setStream((current) => ({ ...current, messages: [...current.messages, optimistic] }));
    setInput("");
    try {
      const { message } = await api.sendMessage(activeId, text);
      setStream((current) => ({
        ...current,
        messages: current.messages.map((m) => (m.id === tempId ? message : m)),
      }));
    } catch (err) {
      setStream((current) => ({
        ...current,
        messages: current.messages.filter((m) => m.id !== tempId),
        error: err instanceof ApiError ? err.message : "发送失败",
      }));
      setInput(text);
    } finally {
      setSending(false);
    }
  }

  async function logout() {
    closeStream();
    try {
      await api.logout();
    } finally {
      onLogout();
    }
  }

  return (
    <div className="workspace">
      <aside className="sidebar">
        <header className="brand">
          <strong>电池化工智能工作台</strong>
          <span className="muted">{user.display_name ?? user.username}</span>
        </header>
        <button className="primary" onClick={createSession}>
          新建会话
        </button>
        <ul className="session-list">
          {sessions.map((session) => (
            <li key={session.id}>
              <button
                className={session.id === activeId ? "session-item active" : "session-item"}
                onClick={() => selectSession(session.id)}
              >
                <span>{session.title ?? "新会话"}</span>
                <small>{STAGE_LABELS[session.stage] ?? session.stage}</small>
              </button>
            </li>
          ))}
        </ul>
        <button className="link" onClick={logout}>
          退出登录
        </button>
      </aside>

      <main className="conversation">
        {!activeId && <p className="empty">请选择或新建一个会话开始对话</p>}
        {activeId && (
          <>
            <section className="messages">
              {stream.messages.map((message) => (
                <article key={message.id} className={`message ${message.role}`}>
                  <header>{message.role === "user" ? "我" : "助手"}</header>
                  <p>{messageText(message)}</p>
                </article>
              ))}
              {stream.streamingText !== null && (
                <article className="message assistant streaming">
                  <header>助手</header>
                  <p>{stream.streamingText || "…"}</p>
                </article>
              )}
              {(stream.error || error) && <p className="error">{stream.error ?? error}</p>}
            </section>
            <form className="composer" onSubmit={sendMessage}>
              <textarea
                value={input}
                onChange={(e) => setInput(e.target.value)}
                placeholder="描述你的研发目标…"
                rows={2}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    e.currentTarget.form?.requestSubmit();
                  }
                }}
              />
              <button type="submit" disabled={sending || !input.trim()}>
                发送
              </button>
            </form>
          </>
        )}
      </main>
    </div>
  );
}
