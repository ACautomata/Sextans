import { useEffect, useRef, useState } from "react";
import type { ApiClient, Goal } from "@sextans/api-client";

const labels: Record<string, string> = {
  running: "执行中", waiting: "等待中", paused: "已暂停",
  blocked: "已阻塞", completed: "已完成", cancelled: "已取消",
};

function ended(goal: Goal) {
  return goal.status === "completed" || goal.status === "cancelled";
}

export function useGoals(api: ApiClient, sessionId: string | null, goalVersion: number) {
  const [snapshot, setSnapshot] = useState<{ sessionId: string; goals: Goal[] }>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const generation = useRef(0);
  const retry = useRef<{ text: string; id: string } | null>(null);

  useEffect(() => {
    const version = ++generation.current;
    setSnapshot(undefined);
    setError("");
    setBusy(false);
    retry.current = null;
    if (!sessionId) return;
    api.listGoals?.(sessionId).then((goals) => {
      if (generation.current === version) setSnapshot({ sessionId, goals });
    }).catch(() => {
      if (generation.current === version) setError("无法加载自主目标，请刷新重试");
    });
    return () => { generation.current++; };
  }, [api, sessionId]);

  const goals = snapshot?.sessionId === sessionId ? snapshot.goals : undefined;
  const current = goals?.find((goal) => !ended(goal));

  useEffect(() => {
    if (!sessionId || !goalVersion || busy) return;
    let stale = false;
    api.listGoals?.(sessionId).then((updated) => {
      if (!stale) setSnapshot({ sessionId, goals: updated });
    }).catch(() => {
      if (!stale) setError("无法刷新自主目标");
    });
    return () => { stale = true; };
  }, [api, sessionId, goalVersion, busy]);

  async function submit(text: string) {
    if (!goals || !sessionId || busy) return false;
    const cancel = text === "cancel";
    if (cancel && !current) {
      setError("当前没有可取消的自主目标");
      return false;
    }
    if (!cancel && current) {
      setError("请先结束当前自主目标");
      return false;
    }
    const version = generation.current;
    setBusy(true);
    setError("");
    try {
      if (!cancel && retry.current?.text !== text) retry.current = { text, id: crypto.randomUUID() };
      const goal = cancel && current
        ? await api.cancelGoal(sessionId, current.id)
        : await api.createGoal(sessionId, text, retry.current!.id);
      if (generation.current !== version) return false;
      retry.current = null;
      setSnapshot({ sessionId, goals: [goal, ...goals.filter((item) => item.id !== goal.id)] });
      return true;
    } catch {
      if (generation.current === version) setError("目标操作失败，请检查当前状态后重试");
      return false;
    } finally {
      if (generation.current === version) setBusy(false);
    }
  }

  return { current, history: goals?.filter(ended), busy, error, submit };
}

function GoalDetails({ goal }: { goal: Goal }) {
  const { progress, report } = goal;
  return (
    <div className="goal-details">
      {progress?.at(-1) && <div>{progress.at(-1)}</div>}
      {progress && progress.length > 1 && (
        <details><summary>此前进展</summary>
          {progress.slice(0, -1).map((item) => <div key={item}>{item}</div>)}
        </details>
      )}
      {report?.partial_results && <div>部分成果：{report.partial_results}</div>}
      {report?.attempts && <div>已尝试：{report.attempts}</div>}
      {report?.missing && <div>仍需：{report.missing}</div>}
      {report?.summary && <strong>{report.summary}</strong>}
      {report?.requirements?.map((item, index) => (
        <div key={index}>
          <div>{item.satisfied ? "已满足" : "未满足"} · {item.requirement}</div>
          <div>依据：{item.evidence}</div>
          <div>局限：{item.limitations}</div>
          {!!item.artifact_ids?.length && <div>产物：{item.artifact_ids.join("、")}</div>}
          {!!item.tool_call_ids?.length && <div>查询：{item.tool_call_ids.join("、")}</div>}
        </div>
      ))}
    </div>
  );
}

export function GoalBar({ goals, readOnly, onSet }: {
  goals: ReturnType<typeof useGoals>;
  readOnly: boolean;
  onSet: () => void;
}) {
  const { current, history, error, busy, submit } = goals;
  if (!history && !error) return null;
  if (readOnly && !current && !history?.length && !error) return null;
  return (
    <section className="goal-bar" aria-label="自主目标">
      {current ? (
        <div className="goal-row">
          <strong>自主目标 · {labels[current.status]}</strong>
          <span>{current.objective}</span>
          {!readOnly && (
            <button className="btn btn-sm" disabled={busy} onClick={() => void submit("cancel")}>
              取消目标
            </button>
          )}
        </div>
      ) : !readOnly && history && (
        <button className="btn btn-sm" disabled={busy} onClick={onSet}>设置自主目标</button>
      )}
      {current && <GoalDetails goal={current} />}
      {!!history?.length && (
        <details>
          <summary>历史目标（{history.length}）</summary>
          {history.map((goal) => (
            <div className="goal-row" key={goal.id}>
              <strong>{labels[goal.status]}</strong>
              <div>{goal.objective}<GoalDetails goal={goal} /></div>
              <time dateTime={goal.updated_at}>{new Date(goal.updated_at).toLocaleString()}</time>
            </div>
          ))}
        </details>
      )}
      {error && <div role="alert">{error}</div>}
    </section>
  );
}
