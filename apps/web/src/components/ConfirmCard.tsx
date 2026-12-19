import { useState } from "react";
import type { InterruptAction } from "@sextans/api-client";
import type { PendingInterrupt } from "../stream";
import { toolLabel } from "../toolNames";

export function ConfirmCard({
  interrupt,
  onResolve,
  busy = false,
}: {
  interrupt: PendingInterrupt;
  onResolve: (action: InterruptAction, args?: Record<string, unknown>) => void;
  busy?: boolean;
}) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(() =>
    JSON.stringify(interrupt.reviews[0]?.input ?? {}, null, 2),
  );
  const [editError, setEditError] = useState<string | null>(null);

  function submitEdit() {
    try {
      const parsed = JSON.parse(draft) as unknown;
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
        throw new Error("args must be an object");
      }
      setEditError(null);
      onResolve("edit", parsed as Record<string, unknown>);
    } catch {
      setEditError("参数格式有误，请检查后重试");
    }
  }

  return (
    <section className="confirm-card">
      <div className="confirm-title">自动审核 · 需您确认</div>
      <div className="confirm-detail">以下查询需要您确认后才会执行</div>
      {interrupt.reviews.map((item) => (
        <div key={item.tool_call_id} className="confirm-item">
          <div className="confirm-tool">{toolLabel(item.tool_name)}</div>
          <p>{item.reason}</p>
          {!editing && <pre>{JSON.stringify(item.input, null, 2)}</pre>}
        </div>
      ))}
      {editing && (
        <label className="confirm-editor">
          查询参数
          <textarea
            aria-label="查询参数"
            value={draft}
            rows={6}
            onChange={(event) => setDraft(event.target.value)}
          />
        </label>
      )}
      {editError && <p className="error">{editError}</p>}
      <div className="confirm-actions">
        {editing ? (
          <>
            <button type="button" className="btn btn-primary btn-sm" disabled={busy} onClick={submitEdit}>
              提交修改
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={busy}
              onClick={() => {
                setEditing(false);
                setEditError(null);
              }}
            >
              取消编辑
            </button>
          </>
        ) : (
          <>
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={busy}
              onClick={() => onResolve("confirm")}
            >
              确认
            </button>
            <button type="button" className="btn btn-sm" disabled={busy} onClick={() => setEditing(true)}>
              编辑参数
            </button>
            <button type="button" className="btn btn-sm" disabled={busy} onClick={() => onResolve("reject")}>
              拒绝
            </button>
          </>
        )}
      </div>
    </section>
  );
}
