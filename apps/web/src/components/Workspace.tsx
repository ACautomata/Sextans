import { useCallback, useEffect, useRef, useState } from "react";
import { ApiClient, ApiError, type Message, type Session, type User } from "@sextans/api-client";
import { applyStreamEvent, emptyStreamState, type StreamState } from "../stream";
import { Composer } from "./Composer";
import { ContextPanel } from "./ContextPanel";
import { LineagePane } from "./LineagePane";
import { MessageStream } from "./MessageStream";
import { TopBar } from "./TopBar";

export function Workspace({
  api,
  user,
  onLogout,
}: {
  api: ApiClient;
  user: User;
  onLogout: () => void;
}) {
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

  const activeSession = sessions.find((session) => session.id === activeId) ?? null;
  const readOnly = activeSession?.status === "archived";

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

  async function sendMessage() {
    const text = input.trim();
    if (!activeId || !text || sending || readOnly) return;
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
    <div className="workbench">
      <TopBar session={activeSession} user={user} />
      <div className="workbench-body">
        <LineagePane
          sessions={sessions}
          activeId={activeId}
          onSelect={selectSession}
          onCreate={createSession}
          onLogout={logout}
        />
        <main className="workbench-center">
          {!activeId ? (
            <>
              <p className="empty">请选择或新建一个会话开始对话</p>
              {error && (
                <p className="error" role="alert">
                  {error}
                </p>
              )}
            </>
          ) : (
            <>
              <MessageStream
                messages={stream.messages}
                streamingText={stream.streamingText}
                error={stream.error ?? error}
              />
              <Composer
                value={input}
                onChange={setInput}
                onSubmit={sendMessage}
                disabled={readOnly}
                sending={sending}
              />
            </>
          )}
        </main>
        <ContextPanel session={activeSession} sessions={sessions} messages={stream.messages} />
      </div>
    </div>
  );
}
