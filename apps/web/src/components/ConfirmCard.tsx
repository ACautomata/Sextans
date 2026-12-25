import { useState } from "react";
import type { InterruptAction } from "@sextans/api-client";
import type { ConfirmationResolution, PendingInterrupt } from "../stream";
import { toolLabel } from "../toolNames";

export function ConfirmCard({
  interrupt,
  onResolve,
  busy = false,
  readOnly = false,
}: {
  interrupt: PendingInterrupt;
  onResolve: (action: InterruptAction, options?: ConfirmationResolution) => void;
  busy?: boolean;
  readOnly?: boolean;
}) {
  const [editing, setEditing] = useState(false);
  const [drafts, setDrafts] = useState<Record<string, string>>(() =>
    Object.fromEntries(
      interrupt.reviews.map((item) => [item.tool_call_id, JSON.stringify(item.input ?? {}, null, 2)]),
    ),
  );
  const [editError, setEditError] = useState<string | null>(null);
  const multiple = interrupt.reviews.length > 1;

  function submitEdit() {
    try {
      const parsed = Object.fromEntries(
        interrupt.reviews.map((item) => {
          const value = JSON.parse(drafts[item.tool_call_id] ?? "{}") as unknown;
          if (value === null || typeof value !== "object" || Array.isArray(value)) {
            throw new Error("args must be an object");
          }
          return [item.tool_call_id, value as Record<string, unknown>];
        }),
      );
      setEditError(null);
      onResolve("edit", multiple
        ? { edits: parsed, expectedVersion: interrupt.version ?? 1 }
        : { args: parsed[interrupt.reviews[0].tool_call_id], expectedVersion: interrupt.version ?? 1 });
    } catch {
      setEditError("参数格式有误，请检查后重试");
    }
  }

  return (
    <section className="confirm-card">
      <div className="confirm-title">自动审核 · 需您确认</div>
      <div className="confirm-detail">
        {interrupt.actorKind === "teammate" ? `协作者 ${interrupt.actorId} · ` : ""}
        以下查询需要您确认后才会执行
      </div>
      {interrupt.reviews.map((item) => (
        <div key={item.tool_call_id} className="confirm-item">
          <div className="confirm-tool">{toolLabel(item.tool_name)}</div>
          <p>{item.reason}</p>
          {!editing && <pre>{JSON.stringify(item.input, null, 2)}</pre>}
          {editing && (
            <label className="confirm-editor">
              {multiple ? `${item.tool_call_id} 查询参数` : "查询参数"}
              <textarea
                aria-label={multiple ? `${item.tool_call_id} 查询参数` : "查询参数"}
                value={drafts[item.tool_call_id]}
                rows={6}
                onChange={(event) => setDrafts((current) => ({
                  ...current, [item.tool_call_id]: event.target.value,
                }))}
              />
            </label>
          )}
        </div>
      ))}
      {editError && <p className="error">{editError}</p>}
      {readOnly ? (
        <div className="artifact-note">只读查看：仅任务所有者可确认或修改此操作</div>
      ) : (
      <div className="confirm-actions">
        {editing ? (
          <>
            <button type="button" className="btn btn-primary btn-sm" disabled={busy} onClick={submitEdit}>
              提交修改
            </button>
            <button type="button" className="btn btn-sm" disabled={busy} onClick={() => {
              setEditing(false);
              setEditError(null);
            }}>取消编辑</button>
          </>
        ) : (
          <>
            <button type="button" className="btn btn-primary btn-sm" disabled={busy}
              onClick={() => onResolve("confirm", { expectedVersion: interrupt.version ?? 1 })}>确认</button>
            <button type="button" className="btn btn-sm" disabled={busy}
              onClick={() => setEditing(true)}>编辑参数</button>
            <button type="button" className="btn btn-sm" disabled={busy}
              onClick={() => onResolve("reject", { expectedVersion: interrupt.version ?? 1 })}>拒绝</button>
          </>
        )}
      </div>
      )}
    </section>
  );
}
