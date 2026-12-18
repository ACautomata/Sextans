import { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiClient,
  ApiError,
  type Artifact,
  type ArtifactAction,
  type InterruptAction,
  type Message,
  type Session,
  type User,
} from "@sextans/api-client";
import { collectCapabilities } from "../domain";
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
  const [stopping, setStopping] = useState(false);
  const [decidingId, setDecidingId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const sourceRef = useRef<EventSource | null>(null);

  const activeSession = sessions.find((session) => session.id === activeId) ?? null;
  const readOnly = activeSession?.status === "archived";
  const running = stream.runState === "running";
  const interrupted = stream.runState === "interrupted";
  const busy = running || interrupted;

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
      let session: Session;
      let messages: Message[];
      let artifacts: Artifact[];
      try {
        const loadArtifacts =
          typeof api.listArtifacts === "function"
            ? api.listArtifacts(sessionId)
            : Promise.resolve([] as Artifact[]);
        [session, messages, artifacts] = await Promise.all([
          api.getSession(sessionId),
          api.listMessages(sessionId),
          loadArtifacts,
        ]);
      } catch {
        setError("无法加载历史消息");
        return;
      }
      setSessions((current) =>
        current.map((item) => (item.id === session.id ? session : item)),
      );
      const runState = session.run_state ?? "idle";
      setStream({
        ...emptyStreamState,
        messages,
        artifacts,
        activeSkills: collectCapabilities(messages),
        runState,
      });
      const after =
        session.last_event_id ??
        (runState === "running" || runState === "interrupted" ? "0-0" : null);
      const source = api.openEventStream(
        sessionId,
        (event) => {
          setStream((current) => applyStreamEvent(current, event));
        },
        after,
      );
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
      setStream((current) => ({ ...current, pendingInterrupt: null }));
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

  async function decideArtifact(
    artifact: Artifact,
    action: ArtifactAction,
    payload?: Record<string, unknown>,
  ) {
    if (!activeId || decidingId) return;
    setDecidingId(artifact.id);
    setError(null);
    try {
      const updated = await api.decideArtifact(activeId, artifact.id, action, payload);
      setStream((current) => ({
        ...current,
        artifacts: current.artifacts.map((item) =>
          item.id === updated.id ? updated : item,
        ),
      }));
    } catch {
      setError("产物操作失败，请重试");
    } finally {
      setDecidingId(null);
    }
  }

  async function stopRun() {
    if (!activeId || stopping) return;
    setStopping(true);
    setError(null);
    try {
      await api.stopRun(activeId);
    } catch {
      setError("停止失败，请重试");
    } finally {
      setStopping(false);
    }
  }

  async function sendMessage() {
    const text = input.trim();
    if (!activeId || !text || sending || readOnly || busy) return;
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
      const message =
        err instanceof ApiError && err.status === 409
          ? "当前会话正在运行，请等待完成或先停止"
          : err instanceof ApiError
            ? err.message
            : "发送失败";
      setStream((current) => ({
        ...current,
        messages: current.messages.filter((m) => m.id !== tempId),
        error: message,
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
                artifacts={stream.artifacts}
                onDecideArtifact={decideArtifact}
                decidingId={decidingId}
              />
              <Composer
                value={input}
                onChange={setInput}
                onSubmit={sendMessage}
                onStop={stopRun}
                disabled={readOnly}
                sending={sending}
                running={running && !readOnly}
                interrupted={interrupted && !readOnly}
                stopping={stopping}
              />
            </>
          )}
        </main>
        <ContextPanel
          session={activeSession}
          sessions={sessions}
          messages={stream.messages}
          artifacts={stream.artifacts}
          activeSkills={stream.activeSkills}
        />
      </div>
    </div>
  );
}
