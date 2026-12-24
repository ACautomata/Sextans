import { useState } from "react";
import type { TeamBoard, Teammate } from "@sextans/api-client";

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
  board = { tasks: [], messages: [] },
  onCancel,
  onRequestAdjustment,
  readOnly = false,
}: {
  teammates: Teammate[];
  board?: TeamBoard;
  onCancel: (teammate: Teammate) => Promise<void>;
  onRequestAdjustment?: (content: string, taskId?: string) => Promise<void>;
  readOnly?: boolean;
}) {
  const [busyId, setBusyId] = useState<string | null>(null);
  const [adjustment, setAdjustment] = useState("");
  const [adjusting, setAdjusting] = useState(false);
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
      <div aria-label="团队任务看板">
        <h4 className="ctx-label">任务看板</h4>
        {board.tasks.length === 0 ? <p className="ctx-empty">暂无共享任务</p> : (
          <ul className="ctx-list">
            {board.tasks.map((task) => (
              <li className="ctx-item" key={task.id}>
                <span>{task.title}</span>
                <span className="ctx-meta">{task.status} · v{task.version}</span>
                {task.detail && <span className="ctx-handoff-prompt">{task.detail}</span>}
                {task.result && <span className="ctx-handoff-prompt">{task.result}</span>}
                {task.blocked_reason && <span className="error">{task.blocked_reason}</span>}
              </li>
            ))}
          </ul>
        )}
      </div>
      <div aria-label="团队消息">
        <h4 className="ctx-label">定向消息</h4>
        {board.messages.length === 0 ? <p className="ctx-empty">暂无协作消息</p> : board.messages.map((message) => (
          <p className="ctx-handoff-prompt" key={message.id}>{message.sender_actor_id} → {message.recipient_actor_id}：{message.content}</p>
        ))}
      </div>
      {onRequestAdjustment && !readOnly && (
        <form onSubmit={async (event) => {
          event.preventDefault();
          if (!adjustment.trim()) return;
          setAdjusting(true);
          try { await onRequestAdjustment(adjustment.trim()); setAdjustment(""); } finally { setAdjusting(false); }
        }}>
          <label htmlFor="team-adjustment">请求主助手调整任务</label>
          <textarea id="team-adjustment" value={adjustment} onChange={(event) => setAdjustment(event.target.value)} disabled={adjusting} />
          <button type="submit" className="btn btn-sm" disabled={adjusting || !adjustment.trim()}>{adjusting ? "发送中…" : "请求调整"}</button>
        </form>
      )}
    </section>
  );
}
