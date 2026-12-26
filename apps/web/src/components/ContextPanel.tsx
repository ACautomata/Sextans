import type {
  Artifact,
  HandoffList,
  HotNote,
  MemoryIndexRevision,
  Message,
  RawArchiveAnomaly,
  RawArchiveRecord,
  RawArchiveStatus,
  Session,
  Teammate,
  TeamBoard,
} from "@sextans/api-client";
import {
  archiveDiagnostics,
  archiveStatusLabel,
  artifactStatusLabel,
  artifactValidationView,
  capabilityLabel,
  collectArtifactRefs,
  collectCapabilities,
  handoffStatusLabel,
} from "../domain";
import { TeamPanel } from "./TeamPanel";

export function ContextPanel({
  session,
  sessions,
  messages,
  artifacts: artifactRecords = [],
  activeSkills,
  handoffs = null,
  rawArchiveStatus = null,
  rawArchiveError = null,
  rawArchiveAnomalies = [],
  rawArchiveRecords = null,
  hotNote = null,
  hotNoteError = null,
  memoryIndexes = [],
  memoryIndexError = null,
  teammates = [],
  teamBoard = { tasks: [], messages: [] },
  onRequestTeamAdjustment,
  onCancelTeammate,
  readOnly = false,
}: {
  session: Session | null;
  sessions: Session[];
  messages: Message[];
  artifacts?: Artifact[];
  activeSkills?: string[];
  handoffs?: HandoffList | null;
  rawArchiveStatus?: RawArchiveStatus | null;
  rawArchiveError?: string | null;
  rawArchiveAnomalies?: RawArchiveAnomaly[];
  rawArchiveRecords?: RawArchiveRecord[] | null;
  hotNote?: HotNote | null;
  hotNoteError?: string | null;
  memoryIndexes?: MemoryIndexRevision[];
  memoryIndexError?: string | null;
  teammates?: Teammate[];
  teamBoard?: TeamBoard;
  onRequestTeamAdjustment?: (
    content: string,
    taskId?: string,
    expectedTaskVersion?: number,
  ) => Promise<void>;
  onCancelTeammate?: (teammate: Teammate) => Promise<void>;
  readOnly?: boolean;
}) {
  const capabilities = activeSkills ?? collectCapabilities(messages);
  const artifacts = collectArtifactRefs(messages);
  const parent = session?.parent_session_id
    ? sessions.find((candidate) => candidate.id === session.parent_session_id) ?? null
    : null;
  const children = session
    ? sessions.filter((candidate) => candidate.parent_session_id === session.id)
    : [];
  const hasHandoffs = parent !== null || children.length > 0;
  const sessionTitle = (id: string | null | undefined, fallback: string) => {
    if (!id) return fallback;
    return sessions.find((candidate) => candidate.id === id)?.title ?? fallback;
  };
  const handoffRecords = handoffs
    ? [
        ...(handoffs.incoming
          ? [
              {
                key: `in-${handoffs.incoming.handoff_id}`,
                text: `来自上级会话「${sessionTitle(
                  handoffs.incoming.from_session_id,
                  "上级会话",
                )}」`,
                detail: handoffs.incoming.prompt,
                status: handoffs.incoming.status,
                creator: handoffs.incoming.created_by ?? "系统",
              },
            ]
          : []),
        ...handoffs.handoffs.map((doc) => ({
          key: `out-${doc.handoff_id}`,
          text: `→ 下游会话「${sessionTitle(doc.to_session_id, "新会话")}」`,
          detail: doc.prompt,
          status: doc.status,
          creator: doc.created_by ?? "系统",
        })),
      ]
    : [];

  return (
    <aside className="context-pane" aria-label="上下文面板">
      <h2 className="pane-title">上下文面板</h2>

      {onCancelTeammate && (
        <TeamPanel teammates={teammates} board={teamBoard} onCancel={onCancelTeammate} onRequestAdjustment={onRequestTeamAdjustment} readOnly={readOnly} />
      )}

      <section className="ctx-block" aria-label="原始档案状态">
        <h3 className="ctx-label">原始档案</h3>
        {rawArchiveError ? (
          <p className="ctx-empty" role="status">原始档案状态暂不可用</p>
        ) : rawArchiveStatus ? (() => {
          const diagnostics = archiveDiagnostics(rawArchiveStatus);
          const prompt = diagnostics.kind === "historical_limited"
            ? rawArchiveStatus.prompt_trimmed
              ? "Prompt 已裁剪，现存原始记录仍保留"
              : "Prompt 未裁剪"
            : archiveStatusLabel(rawArchiveStatus).prompt;
          const mainArchive = diagnostics.kind === "historical_limited" ||
            diagnostics.kind === "not_declared"
            ? diagnostics.summary
            : archiveStatusLabel(rawArchiveStatus).archive;
          return (
            <>
              {diagnostics.kind !== "not_declared" && <p className="ctx-meta">{prompt}</p>}
              <p
                className={rawArchiveStatus.raw_missing && diagnostics.kind !== "historical_limited"
                  ? "error"
                  : "ctx-meta"}
                role="status"
              >
                {mainArchive}
              </p>
              {diagnostics.kind === "object_incomplete" && (
                <p className="error" role="status">{diagnostics.summary}</p>
              )}
              {diagnostics.details.length > 0 && (
                <ul className="ctx-list archive-diagnostics">
                  {diagnostics.details.map((detail) => (
                    <li className="ctx-meta" key={detail}>{detail}</li>
                  ))}
                </ul>
              )}
              {rawArchiveAnomalies.length > 0 && (
                <details>
                  <summary>对象异常（{rawArchiveAnomalies.length} 项）</summary>
                  <ul className="ctx-list">
                    {rawArchiveAnomalies.map((anomaly, index) => (
                      <li className="ctx-meta" key={`${anomaly.kind}-${index}`}>
                        {anomaly.kind === "missing_object" ? "缺失记录" : anomaly.kind === "orphaned_object" ? "孤立对象" : anomaly.kind}
                        {anomaly.object_key ? ` · ${anomaly.object_key}` : ""}
                        {anomaly.detail ? `：${anomaly.detail}` : ""}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
              {rawArchiveRecords !== null && (
                <details>
                  <summary>原始事实记录（{rawArchiveRecords.length} 条）</summary>
                  {rawArchiveRecords.length === 0 ? (
                    <p className="ctx-empty">暂无原始事实记录</p>
                  ) : (
                    <ul className="ctx-list">
                      {rawArchiveRecords.map((record) => (
                        <li className="ctx-item" key={record.id}>
                          <span>#{record.sequence} · {record.kind}</span>
                          <span className="ctx-meta">
                            {record.actor_kind === "main_assistant" ? "主助手" : record.actor_kind} · {record.actor_id}
                          </span>
                          <span className="ctx-meta">
                            {record.history_completeness === "limited" ? "历史有限" : "历史完整"} · 完整性 {record.integrity}
                          </span>
                          <details>
                            <summary>查看原始载荷</summary>
                            <pre>{record.payload_text}</pre>
                          </details>
                        </li>
                      ))}
                    </ul>
                  )}
                </details>
              )}
            </>
          );
        })() : (
          <p className="ctx-empty">正在读取原始档案状态…</p>
        )}
      </section>

      <section className="ctx-block" aria-label="热点笔记">
        <h3 className="ctx-label">热点笔记</h3>
        <p className="ctx-meta">主助手摘要，不是原始事实</p>
        {hotNoteError ? (
          <p className="ctx-empty" role="status">热点笔记暂不可用</p>
        ) : hotNote?.note ? (
          <div className="ctx-hot-note">
            <p className="ctx-meta">版本 {hotNote.version}</p>
            <p className="ctx-meta">作者：{hotNote.note.author_id} · 修订 {hotNote.note.revision_id}</p>
            <p className="ctx-meta">主助手摘要 · 仅笔记 · 内容哈希 {hotNote.note.content_sha256.slice(0, 12)}…</p>
            {hotNote.note.content.goal && <p><strong>当前目标：</strong>{hotNote.note.content.goal}</p>}
            {hotNote.note.content.hotspots.length > 0 && <p><strong>热点：</strong>{hotNote.note.content.hotspots.join("；")}</p>}
            {hotNote.note.content.hypotheses.length > 0 && <p><strong>假设：</strong>{hotNote.note.content.hypotheses.join("；")}</p>}
            {hotNote.note.content.unresolved_questions.length > 0 && <p><strong>未决问题：</strong>{hotNote.note.content.unresolved_questions.join("；")}</p>}
            {hotNote.note.content.retrieval_manual && <details><summary>主助手检索手册（仅笔记）</summary><pre>{hotNote.note.content.retrieval_manual}</pre></details>}
            {hotNote.note.content.source_refs.length > 0 ? (
              <div className="ctx-list">
                {hotNote.note.content.source_refs.map((ref, index) => (
                  <a key={ref} href={`/api/sessions/${session?.id}/raw-records/${ref}`}>
                    原始事实依据 #{index + 1}
                  </a>
                ))}
              </div>
            ) : (
              <p className="ctx-meta">尚未引用原始事实</p>
            )}
          </div>
        ) : (
          <p className="ctx-empty">暂无主助手热点摘要</p>
        )}
      </section>

      <section className="ctx-block" aria-label="语义记忆索引">
        <h3 className="ctx-label">语义记忆索引</h3>
        <p className="ctx-meta">SQL 索引只保存主助手摘要与引用，不代替原始事实或发布凭证</p>
        {memoryIndexError ? <p className="ctx-empty" role="status">语义索引暂不可用</p> : memoryIndexes.length === 0 ? (
          <p className="ctx-empty">暂无主助手主动建立的索引</p>
        ) : (
          <ul className="ctx-list">
            {memoryIndexes.map((index) => (
              <li className="ctx-item" key={index.index_id}>
                <strong>{index.reason}</strong>
                <span className="ctx-meta">SQL 索引 · 版本 {index.version}</span>
                <p>{index.summary}</p>
                <span className="ctx-meta">主助手摘要 · {index.tags.join(" / ")}</span>
                {index.record_refs.map((ref) => (
                  <a key={ref.record_id} href={`/api/sessions/${session?.id}/raw-records/${ref.record_id}`}>
                    原始事实 #{ref.sequence}
                  </a>
                ))}
                {index.record_refs.map((ref) => <span className="ctx-meta" key={`${ref.record_id}-kind`}>{ref.kind}</span>)}
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="ctx-block">
        <h3 className="ctx-label">已启用能力</h3>
        <p className="ctx-meta">由主助手按当前会话启用，不代表产物已确认或发布</p>
        {capabilities.length === 0 ? (
          <p className="ctx-empty">暂无已启用能力</p>
        ) : (
          <div className="chip-row">
            {capabilities.map((capability) => (
              <span className="chip chip-capability" key={capability}>
                {capabilityLabel(capability)}
              </span>
            ))}
          </div>
        )}
      </section>

      <section className="ctx-block">
        <h3 className="ctx-label">产物</h3>
        {artifactRecords.length > 0 ? (
          <ul className="ctx-list">
            {artifactRecords.map((artifact) => (
              <li className="ctx-item" key={artifact.id} title={artifact.id}>
                {artifact.title}
                <span className="ctx-meta">{artifactStatusLabel(artifact.status)}</span>
                <span className="ctx-meta">领域核验</span>
                <span className="ctx-meta">{artifactValidationView(artifact).statusLabel}</span>
                <span className="ctx-meta">归属：当前研发任务</span>
              </li>
            ))}
          </ul>
        ) : artifacts.length === 0 ? (
          <p className="ctx-empty">暂无产物</p>
        ) : (
          <ul className="ctx-list">
            {artifacts.map((ref, index) => (
              <li className="ctx-item" key={ref} title={ref}>
                产物 {index + 1}
                <span className="ctx-meta">{ref.slice(0, 8)}</span>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="ctx-block">
        <h3 className="ctx-label">交接记录</h3>
        {handoffs ? (
          handoffRecords.length === 0 ? (
            <p className="ctx-empty">暂无交接记录</p>
          ) : (
            <ul className="ctx-list">
              {handoffRecords.map((record) => (
                <li className="ctx-item" key={record.key}>
                  {record.text}
                  <span className="ctx-meta">{handoffStatusLabel(record.status)}</span>
                  <span className="ctx-meta">创建者：{record.creator}</span>
                  {record.detail && <span className="ctx-handoff-prompt">{record.detail}</span>}
                </li>
              ))}
            </ul>
          )
        ) : !hasHandoffs ? (
          <p className="ctx-empty">暂无交接记录</p>
        ) : (
          <ul className="ctx-list">
            {parent && (
              <li className="ctx-item">来自上级会话「{parent.title ?? "新会话"}」</li>
            )}
            {children.map((child) => (
              <li className="ctx-item" key={child.id}>
                → 下游会话「{child.title ?? "新会话"}」
              </li>
            ))}
          </ul>
        )}
      </section>
    </aside>
  );
}
