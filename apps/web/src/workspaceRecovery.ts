import type { ApiClient, Message, Session, SSEEvent } from "@sextans/api-client";
import { collectCapabilities } from "./domain";
import { isNewerCursor, messageText, seedTeamBoardActivities, syncSessionState, type StreamState } from "./stream";

// CONNECTING sources keep the browser's retry + Last-Event-ID behavior.
// Browsers can instead enter CLOSED on an HTTP error, including a 5xx.
const OPEN = 1;
const CLOSED = 2;
const RETRY_MS = 3_000;

export function watchSession(
  api: ApiClient,
  session: Session,
  onEvent: (event: SSEEvent, isCurrent: () => boolean) => void,
  refresh: (isCurrent: () => boolean, connected: boolean) => Promise<Session | null>,
  notice: (message: string | null) => void,
) {
  let active: EventSource | null = null;
  let after = session.last_event_id ??
    (session.run_state && session.run_state !== "idle" ? "0-0" : null);
  let interrupted = false;
  let timer: number | undefined;
  let revision = 0;

  async function sync(connected: boolean) {
    window.clearTimeout(timer);
    const source = active;
    const ticket = ++revision;
    const current = () => source === active && ticket === revision;
    if (source?.readyState === CLOSED) {
      timer = window.setTimeout(connect, RETRY_MS);
    }
    const restored = await refresh(current, connected);
    if (!current()) return;
    if (restored?.last_event_id && isNewerCursor(restored.last_event_id, after)) {
      after = restored.last_event_id;
    }
    if (!connected) return;
    if (restored) {
      notice(null);
    } else {
      notice("连接已恢复，正在重试同步会话状态…");
      timer = window.setTimeout(() => void sync(true), RETRY_MS);
    }
  }

  function connect() {
    const source = api.openEventStream(session.id, (event) => {
      if (!current() || event.session_id !== session.id) return;
      if (event.cursor) {
        if (!isNewerCursor(event.cursor, after)) return;
        after = event.cursor;
      }
      onEvent(event, current);
    }, after);
    const current = () => source === active;
    active = source;
    source.onerror = () => {
      if (!current()) return;
      interrupted = true;
      notice("连接已中断，正在重新连接并同步最新状态…");
      void sync(false);
    };
    source.onopen = () => {
      if (!current() || !interrupted) return;
      interrupted = false;
      notice("已重新连接，正在同步最新状态…");
      void sync(true);
    };
  }

  connect();
  return {
    online() {
      interrupted = active?.readyState !== OPEN;
      if (active?.readyState === CLOSED) {
        window.clearTimeout(timer);
        connect();
      } else {
        void sync(!interrupted);
      }
    },
    close() {
      window.clearTimeout(timer);
      const source = active;
      active = null;
      source?.close();
    },
  };
}

// Keep failed reads distinct from empty projections. A failed refresh must not
// erase a previously visible gate, board or message history.
export async function loadProjections(api: ApiClient, id: string, includeContext = true) {
  // A connection error can repeat while the browser reconnects. Only fetch
  // the full context panel when selecting a task or the connection is back.
  const context = includeContext ? api : undefined;
  let historyError: unknown;
  const [
    messages, pending, artifacts, teammates, board, hotNote, indexes,
    archive, anomalies, records,
  ] = await Promise.all([
    api.listMessages(id).catch((error: unknown) => {
      historyError = error;
      return null;
    }),
    api.listPendingConfirmations?.(id).catch(() => null),
    context?.listArtifacts?.(id).catch(() => null),
    context?.listTeammates?.(id).catch(() => null),
    context?.getTeamBoard?.(id).catch(() => null),
    context?.getHotNote?.(id).catch(() => null),
    context?.listMemoryIndexes?.(id).catch(() => null),
    context?.getRawArchiveStatus?.(id).catch(() => null),
    context?.listRawArchiveAnomalies?.(id).catch(() => null),
    context?.listRawArchiveRecords?.(id).catch(() => null),
  ]);
  return { messages, historyError, pending, artifacts, teammates, board, hotNote, indexes, archive, anomalies, records };
}

function reconcileMessages(current: Message[], persisted: Message[]): Message[] {
  // The POST can be acknowledged before or after the history read. Do not
  // collapse repeated user prompts just because their contents happen to match.
  const lastSeq = persisted.at(-1)?.seq ?? 0;
  const events = new Set(persisted.map((item) => item.event_id));
  const local = current.filter((item) => {
    if (item.id.startsWith("temp-")) {
      return !persisted.some((m) =>
        m.seq === item.seq && m.role === "user" && messageText(m) === messageText(item),
      );
    }
    if (item.event_id && events.has(item.event_id)) return false;
    return item.id.startsWith("stream-") || item.seq > lastSeq;
  });
  return [...persisted, ...local];
}

export function hydrateStream(
  current: StreamState,
  session: Session,
  data: Awaited<ReturnType<typeof loadProjections>>,
): StreamState {
  const messages = data.messages
    ? reconcileMessages(current.messages, data.messages)
    : current.messages;
  const next = syncSessionState(current, session, data.pending ?? null);
  const streamingRun = current.collaboration.streamingRunId;
  const streaming = next.runState === "running" &&
    (!session.active_run_id || !streamingRun || session.active_run_id === streamingRun);
  const snapshot: StreamState = {
    ...next,
    messages,
    activeSkills: data.messages ? collectCapabilities(data.messages) : current.activeSkills,
    artifacts: data.artifacts ?? current.artifacts,
    hotNote: data.hotNote ?? current.hotNote,
    memoryIndexes: data.indexes ?? current.memoryIndexes,
    streamingText: streaming ? current.streamingText : null,
    collaboration: {
      ...current.collaboration,
      streamingRunId: streaming ? current.collaboration.streamingRunId : null,
    },
  };
  return data.board ? seedTeamBoardActivities(snapshot, data.board) : snapshot;
}
