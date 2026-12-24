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
  type RawArchiveStatus,
  type Session,
  type Teammate,
  type User,
} from "@sextans/api-client";
import {
  apiErrorMessage,
  collectCapabilities,
  fallbackErrorMessage,
  flattenLineage,
  isSessionReadOnly,
} from "../domain";
import {
  applyStreamEvent,
  applyTeamBoardEvent,
  emptyStreamState,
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
  const interruptKeyRef = useRef<{ interruptId: string; key: string } | null>(null);

  const activeSession = sessions.find((session) => session.id === activeId) ?? null;
  const readOnly = isSessionReadOnly(activeSession);
  const sessionActive = activeSession?.status === "active";
  const composerDisabled = readOnly || !sessionActive;
  const readOnlyReason = activeSession?.kind === "legacy_stage"
    ? "历史阶段会话只读，可浏览消息、脉络、交接与产物"
    : readOnly
    ? activeSession?.status === "archived"
      ? "归档会话只读"
      : "上级会话只读"
    : "会话初始化中";
  const running = stream.runState === "running";
  const interrupted = stream.runState === "interrupted";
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
      closeStream();
      setActiveId(sessionId);
      setError(null);
      setStream(emptyStreamState);
      setHandoffStage(null);
      setHandoffDraft(null);
      setHandoffError(null);
      setRawArchiveStatus(null);
      setRawArchiveError(null);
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
        ]);
        setTeamBoard(loaded[8] ?? { tasks: [], messages: [] });
        teammateList = loaded[5];
        [session, messages, artifacts, handoffList, context, , archiveStatus, hotNote, , indexes] = loaded;
      } catch (err) {
        if (seq === selectionSeqRef.current) setError(fallbackErrorMessage(err, "无法加载历史消息"));
        return;
      }
      if (seq !== selectionSeqRef.current) return;
      setSessions((current) =>
        current.map((item) => (item.id === session.id ? session : item)),
      );
      setHandoffs(handoffList);
      setTeammates(teammateList ?? []);
      setRawArchiveStatus(archiveStatus);
      setRawArchiveError(archiveError);
      setHandoffContext(context);
      const runState = session.run_state ?? "idle";
      const waitingOperationIds = (session.waiting_for ?? []).flatMap((item) =>
        typeof item.operation_id === "string" ? [item.operation_id] : [],
      );
      setStream({
        ...emptyStreamState,
        messages,
        artifacts,
        activeSkills: collectCapabilities(messages),
        runState,
        hotNote,
        memoryIndexes: indexes,
        waitingOperationIds,
      });
      const after =
        session.last_event_id ??
        (runState !== "idle" ? "0-0" : null);
      const source = api.openEventStream(
        sessionId,
        (event) => {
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
        void api
          .getSession(sessionId)
          .then((latest) => {
            if (seq !== selectionSeqRef.current) return;
            setSessions((current) =>
              current.map((item) => (item.id === latest.id ? latest : item)),
            );
            const runState = latest.run_state;
            if (runState) {
              const waitingOperationIds = (latest.waiting_for ?? []).flatMap((item) =>
                typeof item.operation_id === "string" ? [item.operation_id] : [],
              );
              setStream((current) => ({ ...current, runState, waitingOperationIds }));
            }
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
    [api, closeStream],
  );

  useEffect(() => {
    loadSessions()
      .then((list) => {
        setSessions(list);
        if (list.length > 0) void selectSession(list[0].id);
      })
      .catch((err) => setError(fallbackErrorMessage(err, "无法加载会话列表")));
  }, [loadSessions, selectSession]);

  useEffect(() => closeStream, [closeStream]);

  async function createSession() {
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
      setSessions((current) =>
        current.map((session) => (session.id === updated.id ? updated : session)),
      );
    } catch (err) {
      setError(fallbackErrorMessage(err, "切换审核模式失败"));
    }
  }

  async function resolveInterrupt(action: InterruptAction, resolution?: ConfirmationResolution) {
    const pending = stream.pendingInterrupt;
    if (!activeId || !pending || resolving) return;
    const cached = interruptKeyRef.current;
    const idempotencyKey =
      cached && cached.interruptId === pending.interruptId
        ? cached.key
        : newIdempotencyKey();
    interruptKeyRef.current = { interruptId: pending.interruptId, key: idempotencyKey };
    setResolving(true);
    setError(null);
    try {
      await api.resumeInterrupt(
        activeId,
        pending.interruptId,
        { action, ...resolution },
        idempotencyKey,
      );
      setStream((current) => ({ ...current, pendingInterrupt: null }));
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setError("该确认已处理或已失效");
        setStream((current) => ({
          ...current,
          pendingInterrupt: null,
          runState: current.runState === "interrupted" ? "idle" : current.runState,
        }));
      } else {
        setError(fallbackErrorMessage(err, "提交确认失败，请重试"));
      }
    } finally {
      setResolving(false);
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
    if (!activeId) return;
    setError(null);
    try {
      const cancelled = await api.cancelTeammate(activeId, teammate.id);
      setTeammates((current) => current.map((item) => item.id === cancelled.id ? cancelled : item));
    } catch (err) {
      setError(fallbackErrorMessage(err, "取消协作者失败，请重试"));
    }
  }

  async function stopRun() {
    if (!activeId || stopping) return;
    setStopping(true);
    setError(null);
    try {
      await api.stopRun(activeId);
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
    ? sessions.find((session) => session.id === handoffContext.handoff?.from_session_id)
        ?.title ?? "上级会话"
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
              {waiting && (
                <p className="operation-state" role="status">
                  等待异步操作完成；您可以继续输入，结果到达后会自动恢复。
                </p>
              )}
              {stream.pendingInterrupt && (
                <p className="operation-state" role="status">等待您确认后继续。</p>
              )}
              <MessageStream
                messages={stream.messages}
                streamingText={stream.streamingText}
                error={stream.error ?? error}
                reviews={stream.reviews}
                declarations={stream.declarations}
                pendingInterrupt={stream.pendingInterrupt}
                onResolveInterrupt={resolveInterrupt}
                resolving={resolving}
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
                waiting={waiting}
                busy={activeSession?.kind === "research_task" && (running || waiting)}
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
          hotNote={stream.hotNote}
          hotNoteError={hotNoteError}
          memoryIndexes={stream.memoryIndexes}
          memoryIndexError={memoryIndexError}
          teammates={teammates}
          teamBoard={teamBoard}
          onRequestTeamAdjustment={async (content, taskId) => {
            if (activeId) await api.requestTeamAdjustment(activeId, content, taskId);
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
