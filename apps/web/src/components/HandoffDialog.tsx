import { useState } from "react";

export function HandoffDialog({
  targetLabel,
  onGenerate,
  onCancel,
  busy = false,
  error = null,
}: {
  targetLabel: string;
  onGenerate: (instruction: string) => void;
  onCancel: () => void;
  busy?: boolean;
  error?: string | null;
}) {
  const [instruction, setInstruction] = useState("");
  return (
    <div className="dialog-backdrop">
      <div className="dialog" role="dialog" aria-modal="true" aria-label="交接说明">
        <h2 className="dialog-title">交接 → {targetLabel}</h2>
        <p className="dialog-hint">可填写交接说明，助手将据此整理交接文档草稿。</p>
        <label className="dialog-label" htmlFor="handoff-instruction">
          交接说明（可选）
        </label>
        <textarea
          id="handoff-instruction"
          className="dialog-textarea"
          value={instruction}
          onChange={(event) => setInstruction(event.target.value)}
          placeholder="例如：优先考虑成膜性能与成本"
          rows={3}
          disabled={busy}
        />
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
            onClick={() => onGenerate(instruction)}
            disabled={busy}
          >
            {busy ? "正在生成…" : "生成交接文档"}
          </button>
        </div>
      </div>
    </div>
  );
}
