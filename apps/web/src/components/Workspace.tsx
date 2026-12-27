import { useCallback, useEffect, useRef, useState } from "react";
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
  type HotNote,
  type InterruptAction,
  type MemoryIndexRevision,
  type Message,
  type PendingConfirmation,
  type RawArchiveAnomaly,
  type RawArchiveRecord,
  type RawArchiveStatus,
  type Session,
  type TeamBoard,
  type Teammate,
  type User,
} from "@sextans/api-client";
import {
  apiErrorMessage,
  canCreateSession,
  collectCapabilities,
  displayTitle,
  fallbackErrorMessage,
  flattenLineage,
  sessionWriteAccess,
  writeAccessReason,
} from "../domain";
import {
  applyStreamEvent,
  applyTeamBoardEvent,
  emptyStreamState,
  mergePendingConfirmations,
  recordLocalActivity,
  removePendingInterrupt,
  seedTeamBoardActivities,
  syncSessionState,
  type ConfirmationResolution,
  type StreamState,
} from "../stream";
import { Composer } from "./Composer";
import { ContextPanel } from "./ContextPanel";
import { HandoffDialog } from "./HandoffDialog";
import { HandoffPreviewDialog } from "./HandoffPreviewDialog";
import { LineagePane } from "./LineagePane";
import { MessageStream } from "./MessageStream";
import { TopBar } from "./TopBar";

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
  const [error, setError] = useState<string | null>(null);
  const [handoffs, setHandoffs] = useState<HandoffList | null>(null);
  const [rawArchiveStatus, setRawArchiveStatus] = useState<RawArchiveStatus | null>(null);
  const [rawArchiveError, setRawArchiveError] = useState<string | null>(null);
  const [rawArchiveAnomalies, setRawArchiveAnomalies] = useState<RawArchiveAnomaly[]>([]);
  const [rawArchiveRecords, setRawArchiveRecords] = useState<RawArchiveRecord[] | null>(null);
  const [connectionNotice, setConnectionNotice] = useState<string | null>(null);
  const [hotNoteError, setHotNoteError] = useState<string | null>(null);
  const [memoryIndexError, setMemoryIndexError] = useState<string | null>(null);
  const [teammates, setTeammates] = useState<Teammate[]>([]);
  const [teamBoard, setTeamBoard] = useState<import("@sextans/api-client").TeamBoard>({ tasks: [], messages: [] });
  const [handoffContext, setHandoffContext] = useState<HandoffContext | null>(null);
  const [handoffStage, setHandoffStage] = useState<"instruction" | "preview" | null>(null);
  const [handoffDraft, setHandoffDraft] = useState<HandoffDocument | null>(null);
  const [handoffBusy, setHandoffBusy] = useState(false);
  const [handoffError, setHandoffError] = useState<string | null>(null);
  const [retrying, setRetrying] = useState(false);
  const sourceRef = useRef<EventSource | null>(null);
  const selectionSeqRef = useRef(0);
  const syncRevisionRef = useRef(0);
  const reviewModeRevisionRef = useRef<Record<string, number>>({});
  const interruptKeysRef = useRef(new Map<string, { fingerprint: string; key: string }>());

  const activeSession = sessions.find((session) => session.id === activeId) ?? null;
  const writeAccess = sessionWriteAccess(activeSession, user);
  const readOnly = !writeAccess.canWrite;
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
      const reviewRevision = reviewModeRevisionRef.current[sessionId] ?? 0;
      closeStream();
      setActiveId(sessionId);
      setResolving(false);
      setConfirmationSyncFailed(false);
      try {
        window.localStorage.setItem(`sextans.active-session.${user.id}`, sessionId);
      } catch {
        // Storage can be unavailable in privacy-restricted browser contexts.
      }
      setError(null);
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
      setExporting(null);
      setExportError(null);
      let session: Session;
      let messages: Message[];
      let artifacts: Artifact[];
      let handoffList: HandoffList | null;
      let context: HandoffContext | null;
      let archiveStatus: RawArchiveStatus | null = null;
      let teammateList: Teammate[] = [];
      let archiveError: string | null = null;
      let hotNote: HotNote | null = null;
      let indexes: MemoryIndexRevision[] = [];
      let pendingConfirmations: PendingConfirmation[] | null = null;
      let archiveAnomalies: RawArchiveAnomaly[] = [];
      let archiveRecords: RawArchiveRecord[] | null = null;
      let loadedBoard: TeamBoard = { tasks: [], messages: [] };
      try {
        const loadArtifacts =
          typeof api.listArtifacts === "function"
            ? api.listArtifacts(sessionId)
            : Promise.resolve([] as Artifact[]);
        const loadHandoffs =
          typeof api.listHandoffs === "function"
            ? api.listHandoffs(sessionId)
            : Promise.resolve(null);
        const loadContext =
          typeof api.getHandoffContext === "function"
            ? api.getHandoffContext(sessionId)
            : Promise.resolve(null);
        const loadTeammates =
          typeof api.listTeammates === "function"
            ? api.listTeammates(sessionId)
            : Promise.resolve([] as Teammate[]);
        const loadTeamBoard = typeof api.getTeamBoard === "function"
          ? api.getTeamBoard(sessionId)
          : Promise.resolve({ tasks: [], messages: [] });
        const loadRawArchiveStatus =
          typeof api.getRawArchiveStatus === "function"
            ? api.getRawArchiveStatus(sessionId)
            : Promise.resolve(null);
        const loadHotNote =
          typeof api.getHotNote === "function" ? api.getHotNote(sessionId) : Promise.resolve(null);
        const loadIndexes = typeof api.listMemoryIndexes === "function" ? api.listMemoryIndexes(sessionId) : Promise.resolve([]);
        const loadPendingConfirmations =
          typeof api.listPendingConfirmations === "function"
            ? api.listPendingConfirmations(sessionId).catch(() => null as PendingConfirmation[] | null)
            : Promise.resolve(null as PendingConfirmation[] | null);
        const loadRawAnomalies =
          typeof api.listRawArchiveAnomalies === "function"
            ? api.listRawArchiveAnomalies(sessionId).catch(() => [] as RawArchiveAnomaly[])
            : Promise.resolve([] as RawArchiveAnomaly[]);
        const loadRawRecords =
          typeof api.listRawArchiveRecords === "function"
            ? api.listRawArchiveRecords(sessionId).catch(() => null as RawArchiveRecord[] | null)
            : Promise.resolve(null as RawArchiveRecord[] | null);
        const loaded = await Promise.all([
          api.getSession(sessionId),
          api.listMessages(sessionId),
          loadArtifacts,
          loadHandoffs,
          loadContext,
          loadTeammates.catch(() => [] as Teammate[]),
          loadRawArchiveStatus.catch(() => {
            archiveError = "原始档案状态暂不可用";
            return null;
          }),
          loadHotNote.catch(() => {
            setHotNoteError("热点笔记暂不可用");
            return null;
          }),
          loadTeamBoard.catch(() => ({ tasks: [], messages: [] })),
          loadIndexes.catch(() => {
            setMemoryIndexError("语义索引暂不可用");
            return [];
          }),
          loadPendingConfirmations,
          loadRawAnomalies,
          loadRawRecords,
        ]);
        loadedBoard = loaded[8] ?? { tasks: [], messages: [] };
        setTeamBoard(loadedBoard);
        teammateList = loaded[5];
        [session, messages, artifacts, handoffList, context, , archiveStatus, hotNote, , indexes, pendingConfirmations, archiveAnomalies, archiveRecords] = loaded;
      } catch (err) {
        if (seq === selectionSeqRef.current) setError(fallbackErrorMessage(err, "无法加载历史消息"));
        return;
      }
      if (seq !== selectionSeqRef.current) return;
      const reviewChangedWhileLoading =
        (reviewModeRevisionRef.current[session.id] ?? 0) !== reviewRevision;
      setSessions((current) =>
        current.map((item) =>
          item.id === session.id
            ? reviewChangedWhileLoading
              ? { ...session, review_mode: item.review_mode }
              : session
            : item,
        ),
      );
      setHandoffs(handoffList);
      setTeammates(teammateList ?? []);
      setRawArchiveStatus(archiveStatus);
      setRawArchiveError(archiveError);
      setRawArchiveAnomalies(archiveAnomalies);
      setRawArchiveRecords(archiveRecords);
      setHandoffContext(context);
      const runState = session.run_state ?? "idle";
      const waitingOperationIds = (session.waiting_for ?? []).flatMap((item) =>
        typeof item.operation_id === "string" ? [item.operation_id] : [],
      );
      const seededStream: StreamState = seedTeamBoardActivities(
        {
          ...emptyStreamState,
          messages,
          artifacts,
          activeSkills: collectCapabilities(messages),
          runState,
          hotNote,
          memoryIndexes: indexes,
          waitingOperationIds,
        },
        loadedBoard,
      );
      setStream(
        pendingConfirmations !== null
          ? mergePendingConfirmations(seededStream, pendingConfirmations)
          : seededStream,
      );
      const after =
        session.last_event_id ??
        (runState !== "idle" ? "0-0" : null);
      const source = api.openEventStream(
        sessionId,
        (event) => {
          if (event.type === "interrupt.requested" || event.type === "interrupt.resolved") {
            ++syncRevisionRef.current;
          }
          if (event.type === "interrupt.resolved" && typeof event.data.interrupt_id === "string") {
            interruptKeysRef.current.delete(confirmationScope(sessionId, event.data.interrupt_id));
          }
          setConnectionNotice(null);
          setStream((current) => applyStreamEvent(current, event));
          if (event.type === "team.board.updated") {
            setTeamBoard((current) => ({
              tasks: applyTeamBoardEvent(current.tasks, event),
              messages: event.data.message
                ? [...current.messages.filter((item) => item.id !== (event.data.message as import("@sextans/api-client").TeamMessage).id), event.data.message as import("@sextans/api-client").TeamMessage]
                : current.messages,
            }));
          }
          if (
            event.data.actor_kind === "teammate" ||
            (event.type === "tool_call.completed" && event.data.tool_name === "create_teammate")
          ) {
            void api.listTeammates(sessionId).then(setTeammates).catch(() => undefined);
          }
          if (event.type === "session.status") {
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
        after,
      );
      source.onerror = () => {
        // EventSource reconnects automatically with Last-Event-ID; also verify the
        // session is still reachable so an expired session does not stay stuck.
        if (seq !== selectionSeqRef.current) return;
        setConnectionNotice("连接已中断，正在重新连接并同步最新状态…");
        void api
          .getSession(sessionId)
          .then((latest) => {
            if (seq !== selectionSeqRef.current) return;
            setSessions((current) =>
              current.map((item) => (item.id === latest.id ? latest : item)),
            );
            const runState = latest.run_state;
            const waitingOperationIds = (latest.waiting_for ?? []).flatMap((item) =>
              typeof item.operation_id === "string" ? [item.operation_id] : [],
            );
            setStream((current) => ({
              ...current,
              ...(runState ? { runState } : {}),
              waitingOperationIds,
            }));
            void Promise.all([
              api.listMessages(sessionId),
              typeof api.listPendingConfirmations === "function"
                ? api.listPendingConfirmations(sessionId).catch(() => null)
                : Promise.resolve(null),
            ])
              .then(([latestMessages, pending]) => {
                if (seq !== selectionSeqRef.current) return;
                setStream((current) => {
                  const temps = current.messages.filter((item) => item.id.startsWith("temp-"));
                  const serverIds = new Set(latestMessages.map((item) => item.id));
                  let next: StreamState = {
                    ...current,
                    messages: [
                      ...latestMessages,
                      ...temps.filter((item) => !serverIds.has(item.id)),
                    ],
                  };
                  if (pending !== null) next = mergePendingConfirmations(next, pending);
                  return next;
                });
                setConnectionNotice("已重新连接，已同步最新状态");
              })
              .catch(() => undefined);
          })
          .catch((err: unknown) => {
            if (seq !== selectionSeqRef.current) return;
            const expired =
              err instanceof ApiError &&
              (err.status === 401 || err.status === 403 || err.status === 404);
            setError(
              fallbackErrorMessage(
                err,
                expired ? "会话已失效，请重新选择会话" : "连接已中断，请刷新会话状态",
              ),
            );
            source.close();
            if (sourceRef.current === source) sourceRef.current = null;
            void loadSessions()
              .then((list) => setSessions(list))
              .catch(() => undefined);
          });
      };
      sourceRef.current = source;
    },
    [api, closeStream, user.id],
  );

  useEffect(() => {
    loadSessions()
      .then((list) => {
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
      .catch((err) => setError(fallbackErrorMessage(err, "无法加载会话列表")));
  }, [loadSessions, selectSession, user.id]);

  useEffect(() => closeStream, [closeStream]);

  useEffect(() => {
    const handleOffline = () => {
      setConnectionNotice("连接已中断，正在重新连接并同步最新状态…");
    };
    const handleOnline = () => {
      if (activeId) {
        void selectSession(activeId);
      } else {
        setConnectionNotice("已重新连接，正在同步最新状态…");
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
      setError(fallbackErrorMessage(err, "创建会话失败"));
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
      setError(fallbackErrorMessage(err, "切换审核模式失败"));
    }
  }

  async function refreshConfirmations(sessionId: string, conflictedId?: string) {
    const seq = selectionSeqRef.current;
    const revision = ++syncRevisionRef.current;
    const reviewRevision = reviewModeRevisionRef.current[sessionId] ?? 0;
    const isCurrent = () => seq === selectionSeqRef.current && revision === syncRevisionRef.current;
    setResolving(true);
    setError(null);
    try {
      const [latest, pending] = await Promise.all([
        api.getSession(sessionId),
        api.listPendingConfirmations?.(sessionId) ?? [],
      ]);
      if (!isCurrent()) return;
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
    } catch {
      if (isCurrent()) setConfirmationSyncFailed(true);
    } finally {
      if (seq === selectionSeqRef.current) setResolving(false);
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
        setError(fallbackErrorMessage(err, "提交确认失败，请重试"));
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
      setError(fallbackErrorMessage(err, "产物操作失败，请重试"));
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
      setExportError({
        artifactId: artifact.id,
        message: apiErrorMessage(err, "导出失败，请重试"),
      });
    } finally {
      setExporting(null);
    }
  }

  async function cancelTeammate(teammate: Teammate) {
    if (!activeId || readOnly) return;
    setError(null);
    try {
      const cancelled = await api.cancelTeammate(activeId, teammate.id);
      setTeammates((current) => current.map((item) => item.id === cancelled.id ? cancelled : item));
    } catch (err) {
      setError(fallbackErrorMessage(err, "取消协作者失败，请重试"));
      throw err;
    }
  }

  async function stopRun() {
    if (!activeId || stopping || readOnly) return;
    setStopping(true);
    setError(null);
    try {
      const result = await api.stopRun(activeId);
      if (result && result.cancelled === false) {
        setStream((current) =>
          recordLocalActivity(
            { ...current, runState: "cancelled", waitingOperationIds: [] },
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
      setError(fallbackErrorMessage(err, "停止失败，请重试"));
    } finally {
      setStopping(false);
    }
  }

  async function sendMessage() {
    const text = input.trim();
    if (!activeId || !text || sending || readOnly || !sessionActive || interrupted) return;
    setSending(true);
    setError(null);
    const tempId = `temp-${Date.now()}`;
    const idempotencyKey = newIdempotencyKey();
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
      const { message } = await api.sendMessage(activeId, text, idempotencyKey);
      setStream((current) => ({
        ...current,
        messages: current.messages.map((m) => (m.id === tempId ? message : m)),
      }));
    } catch (err) {
      const message =
        err instanceof ApiError && err.status === 409
          ? "当前会话正在运行，请等待完成或先停止"
          : apiErrorMessage(err, "发送失败");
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
      setError(fallbackErrorMessage(err, "重试初始化失败，请稍后再试"));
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
                error={stream.error ?? error}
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
              />
              <Composer
                value={input}
                onChange={setInput}
                onSubmit={sendMessage}
                onStop={stopRun}
                disabled={composerDisabled}
                readOnlyReason={readOnlyReason}
                sending={sending}
                running={running && !composerDisabled}
                interrupted={interrupted && !composerDisabled}
                waiting={waiting && !composerDisabled}
                busy={activeSession?.kind === "research_task" && !composerDisabled && (running || waiting)}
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
