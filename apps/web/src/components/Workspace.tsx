import { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiClient,
  ApiError,
  type InterruptAction,
  type Message,
  type Session,
  type User,
} from "@sextans/api-client";
import { applyStreamEvent, emptyStreamState, type StreamState } from "../stream";
import { Composer } from "./Composer";
import { ContextPanel } from "./ContextPanel";
import { LineagePane } from "./LineagePane";
import { MessageStream } from "./MessageStream";
import { TopBar } from "./TopBar";

function newIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && "randomUUID" in crypto) {
    return crypto.randomUUID();
  }
  return `idem-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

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
  const [resolving, setResolving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const sourceRef = useRef<EventSource | null>(null);

  const activeSession = sessions.find((session) => session.id === activeId) ?? null;
  const readOnly = activeSession?.status === "archived";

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
        setStream({ ...emptyStreamState, messages });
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

  async function toggleReviewMode() {
    if (!activeSession) return;
    const next = activeSession.review_mode === "manual" ? "auto" : "manual";
    setError(null);
    try {
      const updated = await api.setReviewMode(activeSession.id, next);
      setSessions((current) =>
        current.map((session) => (session.id === updated.id ? updated : session)),
      );
    } catch {
      setError("切换审核模式失败");
    }
  }

  async function resolveInterrupt(action: InterruptAction, args?: Record<string, unknown>) {
    const pending = stream.pendingInterrupt;
    if (!activeId || !pending || resolving) return;
    setResolving(true);
    setError(null);
    try {
      await api.resumeInterrupt(
        activeId,
        pending.interruptId,
        args === undefined ? { action } : { action, args },
        newIdempotencyKey(),
      );
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setError("该确认已处理或已失效");
      } else {
        setError("提交确认失败，请重试");
      }
    } finally {
      setResolving(false);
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
      <TopBar
        session={activeSession}
        user={user}
        onToggleReviewMode={toggleReviewMode}
      />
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
                reviews={stream.reviews}
                pendingInterrupt={stream.pendingInterrupt}
                onResolveInterrupt={resolveInterrupt}
                resolving={resolving}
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
