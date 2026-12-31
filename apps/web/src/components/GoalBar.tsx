import { useEffect, useRef, useState } from "react";
import type { ApiClient, Goal } from "@sextans/api-client";

const labels: Record<string, string> = {
  running: "执行中", waiting: "等待中", paused: "已暂停",
  blocked: "已阻塞", completed: "已完成", cancelled: "已取消",
};

function ended(goal: Goal) {
  return goal.status === "completed" || goal.status === "cancelled";
}

export function useGoals(api: ApiClient, sessionId: string | null) {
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
      {!!history?.length && (
        <details>
          <summary>历史目标（{history.length}）</summary>
          {history.map((goal) => (
            <div className="goal-row" key={goal.id}>
              <strong>{labels[goal.status]}</strong>
              <span>{goal.objective}</span>
              <time dateTime={goal.updated_at}>{new Date(goal.updated_at).toLocaleString()}</time>
            </div>
          ))}
        </details>
      )}
      {error && <div role="alert">{error}</div>}
    </section>
  );
}
