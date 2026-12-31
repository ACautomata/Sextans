import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiClient,
  ApiError,
  type Artifact,
  type ArtifactAction,
  type ExportFormat,
  type HandoffContext,
  type HandoffDocument,
  type HandoffEdits,
  type HandoffList,
  type InterruptAction,
  type Message,
  type RawArchiveAnomaly,
  type RawArchiveRecord,
  type RawArchiveStatus,
  type Session,
  type TeamBoard,
  type TeamMessage,
  type Teammate,
  type User,
} from "@sextans/api-client";
import {
  apiErrorMessage,
  artifactFieldMessage,
  canCreateSession,
  displayTitle,
  flattenLineage,
  sessionWriteAccess,
  writeAccessReason,
} from "../domain";
import {
  applyStreamEvent,
  applyTeamBoardEvent,
  emptyStreamState,
  recordLocalActivity,
  removePendingInterrupt,
  syncSessionState,
  type ConfirmationResolution,
  type StreamState,
} from "../stream";
import { hydrateStream, loadProjections, watchSession } from "../workspaceRecovery";
import { interfacesFromArchive, mergeInterfaces } from "../generative-ui/archive";
import { createFreeViewDataResolver } from "../generative-ui/legacy/data";
import { GoalBar, useGoals } from "./GoalBar";
import { Composer } from "./Composer";
import { ContextPanel } from "./ContextPanel";
import { HandoffDialog } from "./HandoffDialog";
import { HandoffPreviewDialog } from "./HandoffPreviewDialog";
import { LineagePane } from "./LineagePane";
import { MessageStream } from "./MessageStream";
import { TopBar } from "./TopBar";
import { artifactRequestNotice, fallbackRequestNotice, requestNotice, useRequestError } from "./useRequestError";

function newIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && "randomUUID" in crypto) {
    return crypto.randomUUID();
  }
  return `idem-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function stableConfirmationValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(stableConfirmationValue);
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>)
        .sort(([left], [right]) => left.localeCompare(right))
        .map(([key, item]) => [key, stableConfirmationValue(item)]),
    );
  }
  return value;
}

function confirmationScope(sessionId: string, interruptId: string): string {
  return JSON.stringify([sessionId, interruptId]);
}

function confirmationKeyFingerprint(
  action: InterruptAction,
  resolution?: ConfirmationResolution,
): string {
  return JSON.stringify({
    action,
    resolution: stableConfirmationValue(resolution ?? null),
  });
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
  const [confirmationSyncFailed, setConfirmationSyncFailed] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [decidingId, setDecidingId] = useState<string | null>(null);
  const [exporting, setExporting] = useState<{
    artifactId: string;
    format: ExportFormat;
  } | null>(null);
  const [exportError, setExportError] = useState<{
    artifactId: string;
    message: string;
  } | null>(null);
  const [error, setError] = useRequestError();
  const [handoffs, setHandoffs] = useState<HandoffList | null>(null);
  const [rawArchiveStatus, setRawArchiveStatus] = useState<RawArchiveStatus | null>(null);
  const [rawArchiveError, setRawArchiveError] = useState<string | null>(null);
  const [rawArchiveAnomalies, setRawArchiveAnomalies] = useState<RawArchiveAnomaly[]>([]);
  const [rawArchiveRecords, setRawArchiveRecords] = useState<RawArchiveRecord[] | null>(null);
  const [connectionNotice, setConnectionNotice] = useState<string | null>(null);
  const [hotNoteError, setHotNoteError] = useState<string | null>(null);
  const [memoryIndexError, setMemoryIndexError] = useState<string | null>(null);
  const [teammates, setTeammates] = useState<Teammate[]>([]);
  const [teamBoard, setTeamBoard] = useState<TeamBoard>({ tasks: [], messages: [] });
  const [handoffContext, setHandoffContext] = useState<HandoffContext | null>(null);
  const [handoffStage, setHandoffStage] = useState<"instruction" | "preview" | null>(null);
  const [handoffDraft, setHandoffDraft] = useState<HandoffDocument | null>(null);
  const [handoffBusy, setHandoffBusy] = useState(false);
  const [handoffError, setHandoffError] = useState<string | null>(null);
  const [retrying, setRetrying] = useState(false);
  const sourceRef = useRef<ReturnType<typeof watchSession> | null>(null);
  const selectionSeqRef = useRef(0);
  const syncRevisionRef = useRef(0);
  const confirmationReadRef = useRef<{ target?: string; dirty: boolean } | null>(null);
  const reviewModeRevisionRef = useRef<Record<string, number>>({});
  const interruptKeysRef = useRef(new Map<string, { fingerprint: string; key: string }>());
  const retryDraftRef = useRef<{ sessionId: string; text: string; key: string } | null>(null);

  const archivedInterfaces = useMemo(
    () => interfacesFromArchive(rawArchiveRecords),
    [rawArchiveRecords],
  );
  const streamInterfaces = useMemo(
    () => mergeInterfaces(stream.interfaces, archivedInterfaces),
    [stream.interfaces, archivedInterfaces],
  );
  const activeSession = sessions.find((session) => session.id === activeId) ?? null;
  const freeViewDataResolver = useMemo(
    () =>
      createFreeViewDataResolver({
        sessionId: activeId,
        tenantId: activeSession?.tenant_id ?? null,
        reviews: stream.reviews,
        artifacts: stream.artifacts,
        hotNote: stream.hotNote,
        teamBoard,
        rawArchiveRecords,
        memoryIndexes: stream.memoryIndexes,
        activities: stream.collaboration.activities,
      }),
    [
      activeId,
      activeSession?.tenant_id,
      stream.reviews,
      stream.artifacts,
      stream.hotNote,
      stream.memoryIndexes,
      stream.collaboration.activities,
      teamBoard,
      rawArchiveRecords,
    ],
  );
  const writeAccess = sessionWriteAccess(activeSession, user);
  const readOnly = !writeAccess.canWrite;
  const goalSession = activeSession?.kind === "research_task" ? activeSession.id : null;
  const [goalVersion, setGoalVersion] = useState(0);
  const goals = useGoals(api, goalSession, goalVersion);
  const sessionActive = activeSession?.status === "active";
  const composerDisabled = readOnly || !sessionActive;
  const readOnlyReason = writeAccessReason(writeAccess) || "会话初始化中";
  const canCreate = canCreateSession(user);
  const running = stream.runState === "running";
  const interrupted = stream.runState === "interrupted";
  const missingConfirmation = interrupted && !stream.pendingInterrupts.some(
    (item) => item.actorKind === "main_assistant",
  );
  const waiting = stream.runState === "waiting";

  const closeStream = useCallback(() => {
    sourceRef.current?.close();
    sourceRef.current = null;
  }, []);

  const loadSessions = useCallback(async (): Promise<Session[]> => {
    if (typeof api.lineage === "function") {
      const roots = await api.lineage();
      return flattenLineage(roots);
    }
    return api.listSessions();
  }, [api]);

  const selectSession = useCallback(
    async (sessionId: string) => {
      const seq = ++selectionSeqRef.current;
      confirmationReadRef.current = null;
      closeStream();
      setActiveId(sessionId);
      setSending(false);
      setStopping(false);
      setResolving(false);
      setConfirmationSyncFailed(false);
      try {
        window.localStorage.setItem(`sextans.active-session.${user.id}`, sessionId);
      } catch {
        // Storage can be unavailable in privacy-restricted browser contexts.
      }
      const clearProjections = () => {
        setStream(emptyStreamState);
        setHandoffStage(null);
        setHandoffDraft(null);
        setHandoffError(null);
        setRawArchiveStatus(null);
        setRawArchiveError(null);
        setRawArchiveAnomalies([]);
        setRawArchiveRecords(null);
        setConnectionNotice(null);
        setHotNoteError(null);
        setMemoryIndexError(null);
        setTeammates([]);
        setTeamBoard({ tasks: [], messages: [] });
        setHandoffs(null);
        setHandoffContext(null);
        setExporting(null);
        setExportError(null);
      };
      setError(null);
      clearProjections();
      const selected = () => seq === selectionSeqRef.current;
      const revision = () => reviewModeRevisionRef.current[sessionId] ?? 0;
      // Archive verification can take seconds. Do not delay the stream, user
      // messages or confirmation state while the context panel is loading.
      let archiveRevision = 0;
      const refreshArchive = () => {
        const request = ++archiveRevision;
        const current = () => selected() && request === archiveRevision;
        void api.getRawArchive?.(sessionId).then(({ status, records }) => {
          if (!current()) return;
          setRawArchiveStatus(status);
          setRawArchiveRecords(records);
          setRawArchiveError(null);
        }).catch(() => {
          if (current()) setRawArchiveError("原始档案状态暂不可用");
        });
        void api.listRawArchiveAnomalies?.(sessionId).then((items) => {
          if (current()) setRawArchiveAnomalies(items);
        }).catch(() => undefined);
      };
      const applySnapshot = (
        session: Session,
        data: Awaited<ReturnType<typeof loadProjections>>,
        reviewRevision: number,
      ) => {
        const reviewChanged = revision() !== reviewRevision;
        setSessions((current) => current.map((item) =>
          item.id !== sessionId ? item : reviewChanged ? { ...session, review_mode: item.review_mode } : session,
        ));
        if (data.teammates) setTeammates(data.teammates);
        if (data.board) setTeamBoard(data.board);
        if (data.hotNote !== undefined) setHotNoteError(data.hotNote === null ? "热点笔记暂不可用" : null);
        if (data.indexes !== undefined) setMemoryIndexError(data.indexes === null ? "语义索引暂不可用" : null);
        setConfirmationSyncFailed(data.pending === null);
        setStream((current) => hydrateStream(current, session, data));
      };

      let session: Session;
      try {
        const reviewRevision = revision();
        const [initial, projections, handoffList, context] = await Promise.all([
          api.getSession(sessionId),
          loadProjections(api, sessionId),
          api.listHandoffs?.(sessionId),
          api.getHandoffContext?.(sessionId),
        ]);
        if (!selected()) return;
        session = initial;
        setHandoffs(handoffList ?? null);
        setHandoffContext(context ?? null);
        applySnapshot(session, projections, reviewRevision);
        refreshArchive();
        if (!projections.messages) setError(fallbackRequestNotice(projections.historyError, "无法加载历史消息"));
      } catch (err) {
        if (selected()) setError(fallbackRequestNotice(err, "无法加载历史消息"));
        return;
      }

      let projectionRevision = 0;
      let teammateRevision = 0;
      sourceRef.current = watchSession(
        api,
        session,
        (event, isCurrent, coveredByHistory) => {
          ++projectionRevision;
          const mainStateChanged = event.data.actor_kind !== "teammate" && [
            "session.status", "run.completed", "operation.waiting", "operation.completed", "error",
          ].includes(event.type);
          const confirmationChanged = event.type === "interrupt.requested" || event.type === "interrupt.resolved";
          if (!coveredByHistory && (mainStateChanged || confirmationChanged)) {
            if (confirmationChanged || event.type === "run.completed" ||
              ["interrupted", "waiting"].includes(String(event.data.status))) {
              setGoalVersion((version) => version + 1);
            }
            const read = confirmationReadRef.current;
            // A decision on this very gate supersedes the in-flight snapshot.
            // Other actors and run transitions only invalidate its contents.
            if (read && (!read.target || event.data.interrupt_id !== read.target)) {
              read.dirty = true;
            } else {
              ++syncRevisionRef.current;
            }
          }
          if (!coveredByHistory && event.type === "interrupt.resolved" && typeof event.data.interrupt_id === "string") {
            interruptKeysRef.current.delete(confirmationScope(sessionId, event.data.interrupt_id));
          }
          setConnectionNotice(null);
          setStream((current) => applyStreamEvent(current, event, coveredByHistory));
          if (!coveredByHistory && event.type === "tool_call.completed" &&
            ["update_goal_progress", "complete_goal", "block_goal"].includes(String(event.data.tool_name))) {
            setGoalVersion((version) => version + 1);
          }
          if (event.type === "team.board.updated") {
            const message = event.data.message as TeamMessage | undefined;
            setTeamBoard((current) => ({
              tasks: applyTeamBoardEvent(current.tasks, event),
              messages: message
                ? [...current.messages.filter((item) => item.id !== message.id), message]
                : current.messages,
            }));
          }
          if (
            event.data.actor_kind === "teammate" ||
            (event.type === "tool_call.completed" && event.data.tool_name === "create_teammate")
          ) {
            const request = ++teammateRevision;
            void api.listTeammates?.(sessionId).then((list) => {
              if (isCurrent() && request === teammateRevision) setTeammates(list);
            }).catch(() => undefined);
          }
          if (!coveredByHistory && event.type === "session.status") {
            const status = String(event.data.status ?? "");
            if (status === "initializing_failed") {
              setSessions((current) =>
                current.map((item) =>
                  item.id === sessionId ? { ...item, status: "initializing_failed" } : item,
                ),
              );
            } else if (["running", "idle", "interrupted", "waiting", "cancelled"].includes(status)) {
              setSessions((current) =>
                current.map((item) =>
                  item.id === sessionId && item.status === "initializing"
                    ? { ...item, status: "active" }
                    : item,
                ),
              );
            }
          }
        },
        async (isCurrent, connected) => {
          const ticket = ++syncRevisionRef.current;
          const snapshot = projectionRevision;
          const current = () => isCurrent() && ticket === syncRevisionRef.current && snapshot === projectionRevision;
          const reviewRevision = revision();
          let latest: Session;
          try {
            latest = await api.getSession(sessionId);
          } catch (err) {
            if (!current() || !(err instanceof ApiError) || ![401, 403, 404].includes(err.status)) return null;
            const expired = ++selectionSeqRef.current;
            closeStream();
            clearProjections();
            setActiveId(null);
            setError("会话已失效，请重新选择会话");
            void loadSessions().then((list) => {
              if (expired === selectionSeqRef.current) setSessions(list);
            }).catch(() => undefined);
            return null;
          }
          if (!current()) return null;
          if (connected) ++teammateRevision;
          const data = await loadProjections(api, sessionId, connected);
          if (!current()) return null;
          applySnapshot(latest, data, reviewRevision);
          if (connected) refreshArchive();
          return data.messages !== null && data.pending !== null ? latest : null;
        },
        setConnectionNotice,
      );
    },
    [api, closeStream, loadSessions, user.id],
  );

  useEffect(() => {
    const initial = selectionSeqRef.current;
    loadSessions()
      .then((list) => {
        if (initial !== selectionSeqRef.current) return;
        setSessions(list);
        let initialId = list[0]?.id;
        try {
          const remembered = window.localStorage.getItem(`sextans.active-session.${user.id}`);
          if (remembered && list.some((session) => session.id === remembered)) {
            initialId = remembered;
          }
        } catch {
          // Fall back to the server ordering when storage is unavailable.
        }
        if (initialId) void selectSession(initialId);
      })
      .catch((err) => {
        if (initial === selectionSeqRef.current) setError(fallbackRequestNotice(err, "无法加载会话列表"));
      });
    return () => {
      ++selectionSeqRef.current;
      closeStream();
    };
  }, [closeStream, loadSessions, selectSession, user.id]);

  useEffect(() => {
    const handleOffline = () => {
      setConnectionNotice("连接已中断，正在重新连接并同步最新状态…");
    };
    const handleOnline = () => {
      if (sourceRef.current) {
        sourceRef.current.online();
      } else if (activeId) {
        void selectSession(activeId);
      }
    };
    window.addEventListener("offline", handleOffline);
    window.addEventListener("online", handleOnline);
    return () => {
      window.removeEventListener("offline", handleOffline);
      window.removeEventListener("online", handleOnline);
    };
  }, [activeId, selectSession]);

  async function createSession() {
    if (!canCreate) return;
    setError(null);
    try {
      const session = await api.createSession({});
      setSessions((current) => [session, ...current]);
      await selectSession(session.id);
    } catch (err) {
      setError(fallbackRequestNotice(err, "创建会话失败"));
    }
  }

  async function toggleReviewMode() {
    if (!activeSession || readOnly) return;
    const next = activeSession.review_mode === "manual" ? "auto" : "manual";
    setError(null);
    try {
      const updated = await api.setReviewMode(activeSession.id, next);
      reviewModeRevisionRef.current[updated.id] =
        (reviewModeRevisionRef.current[updated.id] ?? 0) + 1;
      setSessions((current) =>
        current.map((session) => (session.id === updated.id ? updated : session)),
      );
    } catch (err) {
      setError(fallbackRequestNotice(err, "切换审核模式失败"));
    }
  }

  async function refreshConfirmations(sessionId: string, conflictedId?: string) {
    const seq = selectionSeqRef.current;
    const revision = ++syncRevisionRef.current;
    const reviewRevision = reviewModeRevisionRef.current[sessionId] ?? 0;
    const isCurrent = () => seq === selectionSeqRef.current && revision === syncRevisionRef.current;
    const read = { target: conflictedId, dirty: false };
    confirmationReadRef.current = read;
    setResolving(true);
    setError(null);
    try {
      // Bound the retries during a busy stream and retain the manual sync action.
      for (let attempt = 0; attempt < 3; attempt++) {
        read.dirty = false;
        const [latest, pending] = await Promise.all([
          api.getSession(sessionId),
          api.listPendingConfirmations?.(sessionId) ?? [],
        ]);
        if (!isCurrent()) return;
        if (read.dirty) continue;
        const reviewChanged = (reviewModeRevisionRef.current[sessionId] ?? 0) !== reviewRevision;
        setSessions((current) => current.map((item) =>
          item.id !== sessionId ? item : reviewChanged ? { ...latest, review_mode: item.review_mode } : latest,
        ));
        setStream((current) => syncSessionState(current, latest, pending));
        setConfirmationSyncFailed(false);
        if (conflictedId) {
          setError(pending.some((item) => item.interrupt_id === conflictedId)
            ? "该事项仍需确认，请核对后重试"
            : "该确认已处理或已失效");
        }
        return latest;
      }
      setConfirmationSyncFailed(true);
    } catch (err) {
      if (isCurrent()) {
        setConfirmationSyncFailed(true);
        if (err instanceof ApiError && err.status === 429) setError(fallbackRequestNotice(err, "确认事项同步失败"));
      }
    } finally {
      if (confirmationReadRef.current === read) {
        confirmationReadRef.current = null;
        if (seq === selectionSeqRef.current) setResolving(false);
      }
    }
  }

  async function resolveInterrupt(action: InterruptAction, resolution?: ConfirmationResolution) {
    const pending = stream.pendingInterrupt;
    if (!activeId || !pending || resolving || confirmationSyncFailed || readOnly) return;
    const seq = selectionSeqRef.current;
    const scope = confirmationScope(activeId, pending.interruptId);
    const fingerprint = confirmationKeyFingerprint(action, resolution);
    const cached = interruptKeysRef.current.get(scope);
    const retryKey = cached?.fingerprint === fingerprint ? cached.key : null;
    const idempotencyKey = retryKey ?? newIdempotencyKey();
    interruptKeysRef.current.set(scope, { fingerprint, key: idempotencyKey });
    const isCurrent = () => seq === selectionSeqRef.current &&
      interruptKeysRef.current.get(scope)?.key === idempotencyKey;
    setResolving(true);
    setError(null);
    try {
      await api.resumeInterrupt(
        activeId,
        pending.interruptId,
        { action, ...resolution },
        idempotencyKey,
      );
      if (!isCurrent()) return;
      interruptKeysRef.current.delete(scope);
      if (retryKey) {
        // The receipt identifies the original run, which may have finished already.
        await refreshConfirmations(activeId);
        return;
      }
      ++syncRevisionRef.current;
      setStream((current) => removePendingInterrupt(current, pending.interruptId, pending.version));
    } catch (err) {
      if (seq !== selectionSeqRef.current) return;
      if (err instanceof ApiError && err.status === 409) {
        interruptKeysRef.current.delete(scope);
        await refreshConfirmations(activeId, pending.interruptId);
      } else if (isCurrent()) {
        setError(fallbackRequestNotice(err, "提交确认失败，请重试"));
      }
    } finally {
      if (seq === selectionSeqRef.current) setResolving(false);
    }
  }

  async function decideArtifact(
    artifact: Artifact,
    action: ArtifactAction,
    payload?: Record<string, unknown>,
  ): Promise<boolean> {
    if (!activeId || decidingId || readOnly) return false;
    setDecidingId(artifact.id);
    setError(null);
    try {
      const updated = await api.decideArtifact(activeId, artifact.id, action, payload);
      setStream((current) => ({
        ...current,
        artifacts: current.artifacts.some((item) => item.id === updated.id)
          ? current.artifacts.map((item) => (item.id === updated.id ? updated : item))
          : [...current.artifacts, updated],
      }));
      return true;
    } catch (err) {
      // The edit form owns its inline error and preserves the current draft.
      if (action === "edit") throw err;
      setError(artifactRequestNotice(err, "产物操作失败，请重试"));
      return false;
    } finally {
      setDecidingId(null);
    }
  }

  function triggerDownload(blob: Blob, filename: string) {
    if (typeof URL === "undefined" || typeof URL.createObjectURL !== "function") return;
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
  }

  async function exportArtifact(artifact: Artifact, format: ExportFormat) {
    if (!activeId || exporting || readOnly) return;
    setExporting({ artifactId: artifact.id, format });
    setExportError(null);
    try {
      const result = await api.exportArtifact(activeId, artifact.id, format);
      setStream((current) => ({
        ...current,
        artifacts: current.artifacts.map((item) =>
          item.id === result.artifact.id ? result.artifact : item,
        ),
      }));
      const download = await api.downloadArtifact(activeId, artifact.id, format);
      triggerDownload(download.blob, download.filename);
    } catch (err) {
      const field = artifactFieldMessage(err);
      setExportError({
        artifactId: artifact.id,
        message: field ? `导出失败（${field}）` : apiErrorMessage(err, "导出失败，请重试"),
      });
    } finally {
      setExporting(null);
    }
  }

  async function cancelTeammate(teammate: Teammate) {
    if (!activeId || readOnly) return;
    const cancelled = await api.cancelTeammate(activeId, teammate.id);
    setTeammates((current) => current.map((item) => item.id === cancelled.id ? cancelled : item));
  }

  async function stopRun() {
    if (!activeId || stopping || readOnly) return;
    const seq = selectionSeqRef.current;
    setStopping(true);
    setError(null);
    try {
      const result = await api.stopRun(activeId);
      if (seq !== selectionSeqRef.current) return;
      if (goalSession) setGoalVersion((version) => version + 1);
      if (result && result.cancelled === false) {
        // The runtime may not have started the claimed run yet. A negative
        // acknowledgement alone says nothing about the current session state.
        const latest = await refreshConfirmations(activeId);
        if (!waiting || latest?.run_state !== "cancelled" || seq !== selectionSeqRef.current) return;
        setStream((current) =>
          recordLocalActivity(
            current,
            {
              kind: "cancel",
              actorKind: "system",
              actorId: "system",
              title: "已取消等待",
              detail: "已取消等待中的后台操作，可继续输入新要求",
              raw: { cancelled: false },
            },
          ),
        );
      } else {
        setStream((current) =>
          recordLocalActivity(current, {
            kind: "cancel",
            actorKind: "system",
            actorId: "system",
            title: "已请求停止运行",
            detail: "正在停止当前运行并保存已输出内容",
            raw: { cancelled: true },
          }),
        );
      }
    } catch (err) {
      if (seq === selectionSeqRef.current) setError(fallbackRequestNotice(err, "停止失败，请重试"));
    } finally {
      if (seq === selectionSeqRef.current) setStopping(false);
    }
  }

  async function sendText(rawText: string, clearInput: boolean): Promise<boolean> {
    const text = rawText.trim();
    if (!activeId || !text || sending || readOnly || !sessionActive || (interrupted && !goals.current)) return false;
    const seq = selectionSeqRef.current;
    setSending(true);
    setError(null);
    // Capacity errors and lost responses can both follow a committed Inbox write.
    const retry = retryDraftRef.current;
    const idempotencyKey = retry?.sessionId === activeId && retry.text === text ? retry.key : newIdempotencyKey();
    retryDraftRef.current = { sessionId: activeId, text, key: idempotencyKey };
    const tempId = `temp-${idempotencyKey}`;
    const optimistic: Message = {
      id: tempId,
      event_id: `user:${activeId}:${idempotencyKey}`,
      session_id: activeId,
      seq: (stream.messages[stream.messages.length - 1]?.seq ?? 0) + 1,
      role: "user",
      content: [{ type: "text", text }],
      artifact_refs: [],
      skill_activations: [],
      created_at: new Date().toISOString(),
    };
    setStream((current) => current.messages.some((item) => item.event_id === optimistic.event_id)
      ? current
      : { ...current, messages: [...current.messages, optimistic] });
    if (clearInput) setInput("");
    try {
      const { message, goal_reply: reply } = await api.sendMessage(activeId, text, idempotencyKey);
      if (seq !== selectionSeqRef.current) return false;
      retryDraftRef.current = null;
      if (reply) setGoalVersion((version) => version + 1);
      setStream((current) => ({
        ...current,
        messages: [
          ...current.messages.filter((m) => m.id !== tempId && m.id !== message.id && m.id !== reply?.id),
          message,
          ...(reply ? [reply] : []),
        ].sort((a, b) => a.seq - b.seq),
      }));
      return true;
    } catch (err) {
      if (seq !== selectionSeqRef.current) return false;
      const message =
        err instanceof ApiError && err.status === 409
          ? "当前会话正在运行，请等待完成或先停止"
          : requestNotice(err, "发送失败");
      setStream((current) => ({
        ...current,
        messages: current.messages.filter((m) => m.id !== tempId),
      }));
      setError(message);
      if (clearInput) setInput((draft) => draft || text);
      return false;
    } finally {
      if (seq === selectionSeqRef.current) setSending(false);
    }
  }

  async function sendMessage() {
    if (goalSession && /^\/goal(?:\s|$)/.test(input.trim())) {
      if (readOnly) return;
      const command = input.trim().slice(5).trim();
      if (!command) {
        setInput(goals.current ? "" : "/goal ");
        return;
      }
      const seq = selectionSeqRef.current;
      if (await goals.submit(command) && seq === selectionSeqRef.current) {
        setInput((draft) => draft === input ? "" : draft);
      }
      return;
    }
    await sendText(input, true);
  }

  async function sendContinueAsking(text: string) {
    return sendText(text, false);
  }

  function openHandoff() {
    if (!activeSession || readOnly) return;
    setHandoffError(null);
    setHandoffDraft(null);
    setHandoffStage("instruction");
  }

  async function generateHandoffDraft(instruction: string) {
    if (!activeId || handoffBusy || readOnly) return;
    setHandoffBusy(true);
    setHandoffError(null);
    try {
      const draft = await api.createHandoffDraft(activeId, instruction);
      setHandoffDraft(draft);
      setHandoffStage("preview");
    } catch (err) {
      setHandoffError(apiErrorMessage(err, "生成交接文档失败，请重试"));
    } finally {
      setHandoffBusy(false);
    }
  }

  async function confirmHandoff(edits: HandoffEdits) {
    if (!activeId || !handoffDraft || handoffBusy || readOnly) return;
    setHandoffBusy(true);
    setHandoffError(null);
    try {
      const { session } = await api.confirmHandoff(
        activeId,
        handoffDraft.handoff_id,
        edits,
        newIdempotencyKey(),
      );
      setHandoffStage(null);
      setHandoffDraft(null);
      try {
        const list = await loadSessions();
        setSessions(list);
      } catch {
        setSessions((current) => [...current, session]);
      }
      await selectSession(session.id);
    } catch (err) {
      setHandoffError(apiErrorMessage(err, "交接确认失败，请留在当前会话重试"));
    } finally {
      setHandoffBusy(false);
    }
  }

  async function retryInitialization() {
    if (!activeId || retrying || readOnly) return;
    setRetrying(true);
    setError(null);
    try {
      const updated = await api.retryHandoffInitialization(activeId);
      setSessions((current) =>
        current.map((session) => (session.id === updated.id ? updated : session)),
      );
      await selectSession(updated.id);
    } catch (err) {
      setError(fallbackRequestNotice(err, "重试初始化失败，请稍后再试"));
    } finally {
      setRetrying(false);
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

  const parentTitle = handoffContext?.handoff
    ? displayTitle(
        sessions.find((session) => session.id === handoffContext.handoff?.from_session_id)
          ?.title ?? "上级会话",
      )
    : "上级会话";

  return (
    <div className="workbench">
      <TopBar
        session={activeSession}
        user={user}
        onHandoff={openHandoff}
        onToggleReviewMode={toggleReviewMode}
      />
      <div className="workbench-body">
        <LineagePane
          sessions={sessions}
          activeId={activeId}
          onSelect={selectSession}
          onCreate={createSession}
          onLogout={logout}
          canCreate={canCreate}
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
              {goalSession && (
                <GoalBar goals={goals} readOnly={readOnly} onSet={() => {
                  setInput((draft) => /^\/goal(?:\s|$)/.test(draft) ? draft : `/goal ${draft}`);
                  document.querySelector<HTMLTextAreaElement>(".composer-input")?.focus();
                }} />
              )}
              {activeSession?.status === "initializing_failed" && (
                <div className="init-failed" role="alert">
                  <p>下游会话初始化失败，交接文档已保留。</p>
                  {!readOnly && (
                    <button
                      type="button"
                      className="btn btn-primary btn-sm"
                      onClick={retryInitialization}
                      disabled={retrying}
                    >
                      {retrying ? "正在重试…" : "重试初始化"}
                    </button>
                  )}
                </div>
              )}
              {activeSession?.status === "initializing" && (
                <p className="init-note">正在初始化下游会话…</p>
              )}
              {connectionNotice && (
                <p className="operation-state connection-state" role="status">
                  {connectionNotice}
                </p>
              )}
              {waiting && (
                <div className="operation-state" role="status">
                  <p>等待异步操作完成，可继续输入。</p>
                  {stream.waitingOperationIds.length > 0 && (
                    <p>等待操作：{stream.waitingOperationIds.map((id) => `#${id}`).join("、")}</p>
                  )}
                  {teammates.filter((item) => ["created", "executing", "waiting"].includes(item.status)).length > 0 && (
                    <p>
                      等待协作者：
                      {teammates
                        .filter((item) => ["created", "executing", "waiting"].includes(item.status))
                        .map((item) => `${item.name}（${item.status === "executing" ? "执行中" : item.status === "waiting" ? "等待中" : "已创建"}）`)
                        .join("、")}
                    </p>
                  )}
                </div>
              )}
              {(confirmationSyncFailed || missingConfirmation) && (
                <div className="operation-state" role="status">
                  {confirmationSyncFailed ? "确认事项同步失败。" : "正在等待主助手的确认事项。"}
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={resolving}
                    onClick={() => void refreshConfirmations(activeId)}
                  >
                    重新同步确认事项
                  </button>
                </div>
              )}
              <MessageStream
                messages={stream.messages}
                streamingText={stream.streamingText}
                // SSE failures already have an alert in the activity timeline.
                error={error}
                reviews={stream.reviews}
                declarations={stream.declarations}
                pendingInterrupt={stream.pendingInterrupt}
                onResolveInterrupt={resolveInterrupt}
                resolving={resolving || confirmationSyncFailed}
                artifacts={stream.artifacts}
                onDecideArtifact={decideArtifact}
                decidingId={decidingId}
                handoffDocument={handoffContext?.handoff ?? null}
                handoffFromTitle={parentTitle}
                referencedArtifacts={handoffContext?.artifacts ?? []}
                onExportArtifact={exportArtifact}
                exporting={exporting}
                exportError={exportError}
                readOnly={readOnly}
                activities={stream.collaboration.activities}
                teammateStreaming={stream.collaboration.teammateStreaming}
                interfaces={streamInterfaces}
                legacySurfaceInterfaces={archivedInterfaces}
                sessionId={activeId}
                onContinueAsking={readOnly ? undefined : sendContinueAsking}
                resolveFreeViewData={freeViewDataResolver}
                rawArchiveRecords={rawArchiveRecords}
              />
              <Composer
                value={input}
                onChange={(value) => {
                  retryDraftRef.current = null;
                  setInput(value);
                }}
                onSubmit={sendMessage}
                onStop={stopRun}
                disabled={composerDisabled}
                readOnlyReason={readOnlyReason}
                sending={sending}
                running={running && !composerDisabled}
                interrupted={interrupted && !composerDisabled}
                waiting={waiting && !composerDisabled}
                busy={activeSession?.kind === "research_task" && !composerDisabled && (running || waiting || (interrupted && !!goals.current))}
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
          handoffs={handoffs}
          rawArchiveStatus={rawArchiveStatus}
          rawArchiveError={rawArchiveError}
          rawArchiveAnomalies={rawArchiveAnomalies}
          rawArchiveRecords={rawArchiveRecords}
          hotNote={stream.hotNote}
          hotNoteError={hotNoteError}
          memoryIndexes={stream.memoryIndexes}
          memoryIndexError={memoryIndexError}
          teammates={teammates}
          teamBoard={teamBoard}
          legacySurfaceInterfaces={archivedInterfaces}
          resolveFreeViewData={freeViewDataResolver}
          onContinueAsking={readOnly ? undefined : sendContinueAsking}
          onRequestTeamAdjustment={async (content, taskId, expectedTaskVersion) => {
            if (activeId) {
              await api.requestTeamAdjustment(activeId, content, taskId, expectedTaskVersion);
            }
          }}
          onCancelTeammate={cancelTeammate}
          readOnly={readOnly}
        />
      </div>
      {handoffStage === "instruction" && activeSession && (
        <HandoffDialog
          targetLabel={
            activeSession.stage === "molecule"
              ? "配方筛查"
              : activeSession.stage === "formulation"
                ? "实验材料编写"
                : "下一阶段"
          }
          onGenerate={generateHandoffDraft}
          onCancel={() => setHandoffStage(null)}
          busy={handoffBusy}
          error={handoffError}
        />
      )}
      {handoffStage === "preview" && handoffDraft && (
        <HandoffPreviewDialog
          draft={handoffDraft}
          artifacts={stream.artifacts}
          onConfirm={confirmHandoff}
          onCancel={() => setHandoffStage(null)}
          busy={handoffBusy}
          error={handoffError}
        />
      )}
    </div>
  );
}
