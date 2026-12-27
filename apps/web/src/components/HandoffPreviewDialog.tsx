import { useState } from "react";
import type { Artifact, HandoffDocument, HandoffEdits } from "@sextans/api-client";
import {
  buildHandoffPayload,
  capabilityLabel,
  displayTitle,
  handoffPayloadItems,
  stageLabel,
} from "../domain";

function contextCoverage(report: HandoffDocument["context_report"]): {
  lossy: boolean;
  text: string;
} {
  const unknown = {
    lossy: true,
    text: "未提供上下文来源信息，草稿可能未覆盖全部会话内容，请核对后再确认。",
  };
  if (
    report == null ||
    typeof report.total_messages !== "number" ||
    typeof report.included_messages !== "number" ||
    typeof report.summarized_messages !== "number" ||
    typeof report.dropped_messages !== "number"
  ) {
    return unknown;
  }
  const total = report.total_messages;
  if (total <= 0) return unknown;
  const included = report.included_messages;
  const summarized = report.summarized_messages;
  const dropped = report.dropped_messages;
  const truncated = typeof report.truncated_messages === "number" ? report.truncated_messages : 0;
  if (summarized === 0 && dropped === 0 && truncated === 0 && included >= total) {
    return { lossy: false, text: `已完整纳入当前会话的全部 ${total} 条消息。` };
  }
  const parts: string[] = [];
  if (summarized > 0) parts.push(`${summarized} 条较早消息仅以压缩摘录纳入`);
  if (dropped > 0) parts.push(`${dropped} 条消息因长度限制未纳入`);
  if (truncated > 0) parts.push(`${truncated} 条消息内容被截断`);
  if (parts.length === 0) parts.push(`${Math.max(total - included, 0)} 条消息未纳入`);
  return {
    lossy: true,
    text: `当前会话共 ${total} 条消息：已纳入 ${included} 条原文，${parts.join("，")}。草稿可能未包含全部会话细节，请核对后再确认。`,
  };
}

export function HandoffPreviewDialog({
  draft,
  artifacts = [],
  onConfirm,
  onCancel,
  busy = false,
  error = null,
}: {
  draft: HandoffDocument;
  artifacts?: Artifact[];
  onConfirm: (edits: HandoffEdits) => void;
  onCancel: () => void;
  busy?: boolean;
  error?: string | null;
}) {
  const [prompt, setPrompt] = useState(draft.prompt);
  const items = handoffPayloadItems(draft);
  const [selected, setSelected] = useState<string[]>(items.map((item) => item.key));
  const targetLabel = stageLabel(draft.to_stage);
  const coverage = contextCoverage(draft.context_report);
  const artifactTitles = draft.artifact_refs.map((ref) => {
    const match = artifacts.find((artifact) => artifact.id === ref);
    return match ? displayTitle(match.title) : `产物 ${ref.slice(0, 8)}`;
  });

  function toggle(key: string) {
    setSelected((current) =>
      current.includes(key) ? current.filter((item) => item !== key) : [...current, key],
    );
  }

  function confirm() {
    onConfirm({ prompt, payload: buildHandoffPayload(draft, selected) });
  }

  return (
    <div className="dialog-backdrop">
      <div className="dialog dialog-wide" role="dialog" aria-modal="true" aria-label="交接文档预览">
        <h2 className="dialog-title">交接文档预览</h2>

        <dl className="handoff-preview-meta">
          <div>
            <dt>目标阶段</dt>
            <dd>{targetLabel}</dd>
          </div>
          <div>
            <dt>交接说明</dt>
            <dd>{draft.instruction || "（未填写）"}</dd>
          </div>
          <div>
            <dt>引用产物</dt>
            <dd>{artifactTitles.length > 0 ? artifactTitles.join("、") : "无"}</dd>
          </div>
          <div>
            <dt>建议启用能力</dt>
            <dd>
              {draft.suggested_skills.length > 0 ? (
                <span className="chip-row">
                  {draft.suggested_skills.map((skill) => (
                    <span className="chip" key={skill}>
                      {capabilityLabel(skill)}
                    </span>
                  ))}
                </span>
              ) : (
                "无"
              )}
            </dd>
          </div>
          <div>
            <dt>下游会话</dt>
            <dd>
              将在「{targetLabel}」阶段新建下游会话，仅可见交接文档与引用产物。
            </dd>
          </div>
          <div>
            <dt>上下文范围</dt>
            <dd>
              <span
                className={
                  coverage.lossy
                    ? "handoff-context-note handoff-context-loss"
                    : "handoff-context-note"
                }
              >
                {coverage.text}
              </span>
            </dd>
          </div>
        </dl>

        <label className="dialog-label" htmlFor="handoff-prompt">
          任务说明
        </label>
        <textarea
          id="handoff-prompt"
          className="dialog-textarea"
          value={prompt}
          onChange={(event) => setPrompt(event.target.value)}
          rows={4}
          disabled={busy}
        />

        <fieldset className="handoff-payload">
          <legend className="dialog-label">结构化数据</legend>
          {items.length === 0 ? (
            <p className="ctx-empty">暂无结构化条目</p>
          ) : (
            <ul className="handoff-payload-list">
              {items.map((item) => (
                <li key={item.key}>
                  <label className="handoff-payload-item">
                    <input
                      type="checkbox"
                      checked={selected.includes(item.key)}
                      onChange={() => toggle(item.key)}
                      disabled={busy}
                    />
                    <span>{item.label}</span>
                    {item.detail && <span className="ctx-meta">{item.detail}</span>}
                  </label>
                </li>
              ))}
            </ul>
          )}
        </fieldset>

        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}
        <div className="dialog-actions">
          <button type="button" className="btn btn-sm" onClick={onCancel} disabled={busy}>
            取消
          </button>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            onClick={confirm}
            disabled={busy || !prompt.trim()}
          >
            {busy ? "正在确认…" : "确认交接"}
          </button>
        </div>
      </div>
    </div>
  );
}
