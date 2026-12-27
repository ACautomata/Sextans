import { useState } from "react";
import { ApiError, type TeamBoard, type Teammate } from "@sextans/api-client";
import { actorLabel, apiErrorMessage, displayTitle } from "../domain";
import {
  SurfaceInterface,
  useSurfaceReplacement,
} from "../generative-ui/SurfaceInterface";
import type { FreeViewDataResolver } from "../generative-ui/free-view/data";
import type { GeneratedInterfaceRecord } from "../generative-ui/types";

const statusLabels: Record<Teammate["status"], string> = {
  created: "已创建",
  executing: "执行中",
  waiting: "等待中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

const TASK_STATUS_LABELS: Record<string, string> = {
  pending: "待执行",
  ready: "待开始",
  blocked: "受阻",
  executing: "执行中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

export function TeamPanel({
  teammates,
  board = { tasks: [], messages: [] },
  interfaces = [],
  sessionId = null,
  resolveFreeViewData,
  onContinueAsking,
  onCancel,
  onRequestAdjustment,
  readOnly = false,
}: {
  teammates: Teammate[];
  board?: TeamBoard;
  interfaces?: readonly GeneratedInterfaceRecord[];
  sessionId?: string | null;
  resolveFreeViewData?: FreeViewDataResolver;
  onContinueAsking?: (text: string) => void | boolean | Promise<void | boolean>;
  onCancel: (teammate: Teammate) => Promise<void>;
  onRequestAdjustment?: (
    content: string,
    taskId?: string,
    expectedTaskVersion?: number,
  ) => Promise<void>;
  readOnly?: boolean;
}) {
  const [busyId, setBusyId] = useState<string | null>(null);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const [adjustment, setAdjustment] = useState("");
  const [adjustError, setAdjustError] = useState<string | null>(null);
  const [selectedTaskId, setSelectedTaskId] = useState("");
  const [adjusting, setAdjusting] = useState(false);
  const boardSurface = useSurfaceReplacement("team_board", interfaces, sessionId);

  async function cancel(teammate: Teammate) {
    setBusyId(teammate.id);
    setCancelError(null);
    try {
      await onCancel(teammate);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setCancelError("取消协作者失败：协作者可能已完成或已取消");
      } else {
        setCancelError(`取消协作者失败：${apiErrorMessage(err, "请稍后重试")}`);
      }
    } finally {
      setBusyId(null);
    }
  }

  async function submitAdjustment() {
    const content = adjustment.trim();
    if (!content) return;
    setAdjusting(true);
    setAdjustError(null);
    const target = board.tasks.find((task) => task.id === selectedTaskId);
    try {
      if (target) {
        await onRequestAdjustment?.(content, target.id, target.version);
      } else {
        await onRequestAdjustment?.(content);
      }
      setAdjustment("");
      setSelectedTaskId("");
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setAdjustError("任务版本已变化，已保留请求草稿；请刷新看板后重试");
      } else {
        setAdjustError(`请求调整失败，草稿已保留：${apiErrorMessage(err, "请稍后重试")}`);
      }
    } finally {
      setAdjusting(false);
    }
  }

  const hasCollaborators = teammates.length > 0;
  const hasTasks = board.tasks.length > 0;
  const hasMessages = board.messages.length > 0;
  const canRequestAdjustment = Boolean(onRequestAdjustment && !readOnly);
  const boardReplaced = boardSurface.replaced;
  if (!hasCollaborators && !hasTasks && !hasMessages && !canRequestAdjustment) return null;

  return (
    <section className="ctx-block" aria-label="协作者团队">
      <h3 className="ctx-label">协作者团队</h3>
      {!boardSurface.renderFailed && (
        <SurfaceInterface
          surface="team_board"
          interfaces={interfaces}
          sessionId={sessionId}
          onContinueAsking={onContinueAsking}
          resolveFreeViewData={resolveFreeViewData}
          onRenderError={boardSurface.onRenderError}
        />
      )}
      {hasCollaborators && (
        <>
          <ul className="ctx-list">
            {teammates.map((teammate) => (
              <li className="ctx-item" key={teammate.id}>
                <span>{teammate.name}</span>
                <span className="ctx-meta">{statusLabels[teammate.status]}</span>
                <span className="ctx-handoff-prompt">{teammate.task}</span>
                {teammate.result && <span className="ctx-handoff-prompt">{teammate.result}</span>}
                {teammate.error != null && (
                  <details>
                    <summary>查看协作者失败详情</summary>
                    <pre>{JSON.stringify(teammate.error, null, 2)}</pre>
                  </details>
                )}
                {teammate.raw_record_refs.map((ref) => (
                  <a key={ref} href={`/api/sessions/${teammate.research_task_id}/raw-records/${ref}`}>
                    原始事实
                  </a>
                ))}
                {["created", "executing", "waiting"].includes(teammate.status) && !readOnly && (
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={busyId === teammate.id}
                    onClick={() => void cancel(teammate)}
                  >
                    {busyId === teammate.id ? "取消中…" : "取消协作者"}
                  </button>
                )}
              </li>
            ))}
          </ul>
          {cancelError && <p className="error" role="alert">{cancelError}</p>}
        </>
      )}
      {hasTasks && (
        <div aria-label="团队任务看板">
          <h4 className="ctx-label">任务看板</h4>
          <ul className="ctx-list">
            {board.tasks.map((task) => (
              <li className="ctx-item" key={task.id}>
                <span>{displayTitle(task.title)}</span>
                <span className="ctx-meta">{TASK_STATUS_LABELS[task.status] ?? task.status}</span>
                <span className="ctx-meta">创建者：{actorLabel(task.creator_actor_id)}</span>
                <span className="ctx-meta">负责：{actorLabel(task.assignee_actor_id)}</span>
                {task.dependencies.length > 0 && (
                  <span className="ctx-meta">依赖：{task.dependencies.join("、")}</span>
                )}
                {!boardReplaced && task.detail && (
                  <span className="ctx-handoff-prompt">{task.detail}</span>
                )}
                {!boardReplaced && task.result && (
                  <span className="ctx-handoff-prompt">{task.result}</span>
                )}
                {task.blocked_reason && <span className="error">{task.blocked_reason}</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
      {hasMessages && !boardReplaced && (
        <div aria-label="团队消息">
          <h4 className="ctx-label">定向消息</h4>
          {board.messages.map((message) => (
            <p className="ctx-handoff-prompt" key={message.id}>
              {actorLabel(message.sender_actor_id)} 发给 {actorLabel(message.recipient_actor_id)}：{message.content}
            </p>
          ))}
        </div>
      )}
      {onRequestAdjustment && !readOnly && (
        <form onSubmit={async (event) => {
          event.preventDefault();
          await submitAdjustment();
        }}>
          <label htmlFor="team-adjustment-task">调整目标</label>
          <select
            id="team-adjustment-task"
            value={selectedTaskId}
            onChange={(event) => setSelectedTaskId(event.target.value)}
            disabled={adjusting}
          >
            <option value="">全部任务（不指定）</option>
            {board.tasks.map((task) => (
              <option key={task.id} value={task.id}>
                {displayTitle(task.title)}（{TASK_STATUS_LABELS[task.status] ?? task.status}）
              </option>
            ))}
          </select>
          <label htmlFor="team-adjustment">请求主助手调整任务</label>
          <textarea id="team-adjustment" value={adjustment} onChange={(event) => setAdjustment(event.target.value)} disabled={adjusting} />
          {adjustError && <p className="error" role="alert">{adjustError}</p>}
          <button type="submit" className="btn btn-sm" disabled={adjusting || !adjustment.trim()}>{adjusting ? "发送中…" : "请求调整"}</button>
        </form>
      )}
    </section>
  );
}
