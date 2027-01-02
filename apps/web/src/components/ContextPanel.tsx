import type {
  Artifact,
  CompactionSettings,
  MemoryCard,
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
  displayTitle,
} from "../domain";
import { ContextCompactionBlock, type CompactionSettingsInput } from "./ContextCompactionBlock";
import { TeamPanel } from "./TeamPanel";
import { LegacySurfaceReplay } from "../generative-ui/LegacySurfaceReplay";
import type { FreeViewDataResolver } from "../generative-ui/legacy/data";
import type { GeneratedInterfaceRecord } from "../generative-ui/types";
import type { ContextUsage } from "../stream";

export function ContextPanel({
  session,
  messages,
  artifacts: artifactRecords = [],
  activeSkills,
  rawArchiveStatus = null,
  rawArchiveError = null,
  rawArchiveAnomalies = [],
  rawArchiveRecords = null,
  memoryCards = [],
  memoryCardsError = null,
  contextUsage = null,
  compactionSettings = null,
  compactionSettingsError = null,
  onSaveCompactionSettings,
  teammates = [],
  teamBoard = { tasks: [], messages: [] },
  legacySurfaceInterfaces = [],
  resolveFreeViewData,
  onContinueAsking,
  onRequestTeamAdjustment,
  onCancelTeammate,
  readOnly = false,
}: {
  session: Session | null;
  messages: Message[];
  artifacts?: Artifact[];
  activeSkills?: string[];
  rawArchiveStatus?: RawArchiveStatus | null;
  rawArchiveError?: string | null;
  rawArchiveAnomalies?: RawArchiveAnomaly[];
  rawArchiveRecords?: RawArchiveRecord[] | null;
  memoryCards?: MemoryCard[];
  memoryCardsError?: string | null;
  contextUsage?: ContextUsage | null;
  compactionSettings?: CompactionSettings | null;
  compactionSettingsError?: string | null;
  onSaveCompactionSettings?: (
    input: CompactionSettingsInput,
  ) => Promise<CompactionSettings>;
  teammates?: Teammate[];
  teamBoard?: TeamBoard;
  legacySurfaceInterfaces?: readonly GeneratedInterfaceRecord[];
  resolveFreeViewData?: FreeViewDataResolver;
  onContinueAsking?: (text: string) => void | boolean | Promise<void | boolean>;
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
  const sessionId = session?.id ?? null;

  return (
    <aside className="context-pane" aria-label="上下文面板">
      <h2 className="pane-title">上下文面板</h2>

      <ContextCompactionBlock
        usage={contextUsage}
        settings={compactionSettings}
        settingsError={compactionSettingsError}
        onSaveSettings={onSaveCompactionSettings}
      />

      {onCancelTeammate && (
        <TeamPanel
          teammates={teammates}
          board={teamBoard}
          legacySurfaceInterfaces={legacySurfaceInterfaces}
          sessionId={session?.id ?? null}
          resolveFreeViewData={resolveFreeViewData}
          onContinueAsking={onContinueAsking}
          onCancel={onCancelTeammate}
          onRequestAdjustment={onRequestTeamAdjustment}
          readOnly={readOnly}
        />
      )}

      <section className="ctx-block" aria-label="原始档案状态">
        <h3 className="ctx-label">原始档案</h3>
        {rawArchiveError ? (
          <p className="ctx-empty" role="status">原始档案状态暂不可用</p>
        ) : rawArchiveStatus ? (() => {
          const diagnostics = archiveDiagnostics(rawArchiveStatus);
          const prompt = rawArchiveStatus.prompt_trimmed
            ? diagnostics.kind === "historical_limited"
              ? "上下文已裁剪，现存原始记录仍保留"
              : archiveStatusLabel(rawArchiveStatus).prompt
            : null;
          const mainArchive = diagnostics.kind === "historical_limited" ||
            diagnostics.kind === "not_declared"
            ? diagnostics.summary
            : archiveStatusLabel(rawArchiveStatus).archive;
          return (
            <>
              {diagnostics.kind !== "not_declared" && prompt && <p className="ctx-meta">{prompt}</p>}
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
                      <li className="ctx-meta ctx-inline" key={`${anomaly.kind}-${index}`}>
                        <span>
                          {anomaly.kind === "missing_object" ? "缺失记录" : anomaly.kind === "orphaned_object" ? "孤立对象" : anomaly.kind}
                        </span>
                        {anomaly.object_key && <span>{anomaly.object_key}</span>}
                        {anomaly.detail && <span>{anomaly.detail}</span>}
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
                          <span className="ctx-inline">
                            <span>#{record.sequence}</span>
                            <span>{record.kind}</span>
                          </span>
                          <span className="ctx-meta">
                            {record.actor_kind === "main_assistant" ? "主助手" : record.actor_kind} {record.actor_id}
                          </span>
                          <span className="ctx-meta">
                            {record.history_completeness === "limited" ? "历史有限" : "历史完整"}，完整性 {record.integrity}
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

      <section className="ctx-block" aria-label="记忆卡片">
        <h3 className="ctx-label">记忆卡片</h3>
        {memoryCardsError ? (
          <p className="ctx-empty" role="status">记忆卡片暂不可用</p>
        ) : memoryCards.length === 0 ? (
          <p className="ctx-empty">暂无记忆卡片</p>
        ) : (
          <>
            {[
              { label: "置顶记忆卡片", title: "置顶（L0）", cards: memoryCards.filter((card) => card.pinned) },
              { label: "未置顶记忆卡片", title: "未置顶（L1）", cards: memoryCards.filter((card) => !card.pinned) },
            ]
              .filter((group) => group.cards.length > 0)
              .map((group) => (
                <section className="ctx-card-group" aria-label={group.label} key={group.label}>
                  <h4 className="ctx-label">{group.title}</h4>
                  <ul className="ctx-list">
                    {group.cards.map((card) => (
                      <li className="ctx-item" key={card.card_id}>
                        <span className="ctx-inline">
                          <strong>{card.key}</strong>
                          <span className="ctx-meta">{card.kind}</span>
                          <span className="ctx-meta">版本 {card.version}</span>
                          <span className="ctx-meta">Agent 摘要</span>
                        </span>
                        {card.value && <p>{card.value}</p>}
                        {card.tags.length > 0 && (
                          <span className="ctx-meta">标签：{card.tags.join("、")}</span>
                        )}
                        <span className="ctx-meta">
                          {card.actor_kind === "main_assistant" ? "主助手" : card.actor_kind} {card.actor_id}
                        </span>
                        {card.refs.length > 0 && (
                          <div className="ctx-list">
                            {card.refs.map((ref, index) => (
                              <a key={ref} href={`/api/sessions/${sessionId}/raw-records/${ref}`}>
                                原始事实 #{index + 1}
                              </a>
                            ))}
                          </div>
                        )}
                      </li>
                    ))}
                  </ul>
                </section>
              ))}
          </>
        )}
        <LegacySurfaceReplay
          surface="hot_note"
          interfaces={legacySurfaceInterfaces}
          sessionId={sessionId}
          onContinueAsking={onContinueAsking}
          resolveFreeViewData={resolveFreeViewData}
        />
        <LegacySurfaceReplay
          surface="memory_index"
          interfaces={legacySurfaceInterfaces}
          sessionId={sessionId}
          onContinueAsking={onContinueAsking}
          resolveFreeViewData={resolveFreeViewData}
        />
      </section>

      <section className="ctx-block">
        <h3 className="ctx-label">已启用能力</h3>
        {capabilities.length === 0 ? (
          <p className="ctx-empty">暂无已启用能力</p>
        ) : (
          <div className="chip-row">
            {capabilities.map((capability) => (
              <span className="chip" key={capability}>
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
                <span>{displayTitle(artifact.title)}</span>
                <span className="ctx-meta">{artifactStatusLabel(artifact.status)}</span>
                <span className="ctx-meta">{artifactValidationView(artifact).statusLabel}</span>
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
              </li>
            ))}
          </ul>
        )}
      </section>
    </aside>
  );
}
