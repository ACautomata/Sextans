import { useState } from "react";
import type { Teammate } from "@sextans/api-client";

const statusLabels: Record<Teammate["status"], string> = {
  created: "已创建",
  executing: "执行中",
  waiting: "等待中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

export function TeamPanel({
  teammates,
  onCancel,
  readOnly = false,
}: {
  teammates: Teammate[];
  onCancel: (teammate: Teammate) => Promise<void>;
  readOnly?: boolean;
}) {
  const [busyId, setBusyId] = useState<string | null>(null);
  async function cancel(teammate: Teammate) {
    setBusyId(teammate.id);
    try {
      await onCancel(teammate);
    } finally {
      setBusyId(null);
    }
  }
  return (
    <section className="ctx-block" aria-label="协作者团队">
      <h3 className="ctx-label">协作者团队</h3>
      {teammates.length === 0 ? (
        <p className="ctx-empty">暂无协作者</p>
      ) : (
        <ul className="ctx-list">
          {teammates.map((teammate) => (
            <li className="ctx-item" key={teammate.id}>
              <span>{teammate.name}</span>
              <span className="ctx-meta">{statusLabels[teammate.status]}</span>
              <span className="ctx-handoff-prompt">{teammate.task}</span>
              {teammate.result && <span className="ctx-handoff-prompt">{teammate.result}</span>}
              {["created", "executing", "waiting"].includes(teammate.status) && !readOnly && (
                <button
                  type="button"
                  className="btn btn-sm"
                  aria-label="取消协作者"
                  disabled={busyId === teammate.id}
                  onClick={() => void cancel(teammate)}
                >
                  {busyId === teammate.id ? "取消中…" : "取消"}
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
