import { useState } from "react";
import type { Artifact, HandoffDocument, HandoffEdits } from "@sextans/api-client";
import {
  buildHandoffPayload,
  capabilityLabel,
  handoffPayloadItems,
  stageLabel,
} from "../domain";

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
  const artifactTitles = draft.artifact_refs.map((ref) => {
    const match = artifacts.find((artifact) => artifact.id === ref);
    return match ? match.title : `产物 ${ref.slice(0, 8)}`;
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
            <dd>{artifactTitles.length > 0 ? artifactTitles.join("、") : "暂无引用产物"}</dd>
          </div>
          <div>
            <dt>建议启用能力</dt>
            <dd>
              {draft.suggested_skills.length > 0 ? (
                <span className="chip-row">
                  {draft.suggested_skills.map((skill) => (
                    <span className="chip chip-capability" key={skill}>
                      {capabilityLabel(skill)}
                    </span>
                  ))}
                </span>
              ) : (
                "暂无建议能力"
              )}
            </dd>
          </div>
          <div>
            <dt>下游会话</dt>
            <dd>
              将在「{targetLabel}」阶段新建下游会话，仅可见本交接文档与引用产物，看不到当前会话的聊天记录。
            </dd>
          </div>
        </dl>

        <label className="dialog-label" htmlFor="handoff-prompt">
          任务说明
        </label>
        <textarea
          id="handoff-prompt"
          className="dialog-textarea"
          aria-label="任务说明"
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
