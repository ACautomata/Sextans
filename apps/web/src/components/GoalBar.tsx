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
  const [limit, setLimit] = useState("");
  const generation = useRef(0);
  const retry = useRef<{ text: string; id: string } | null>(null);

  useEffect(() => {
    const version = ++generation.current;
    setSnapshot(undefined);
    setLimit("");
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

  async function submit(text: string, raise = false) {
    if (!goals || !sessionId || busy) return false;
    const resume = /^resume(?:\s+([\s\S]+))?$/.exec(text);
    const control = raise || resume || text === "pause" || text === "cancel";
    if ((resume || raise) && current?.usage_unresolved) {
      setError(current.notice || "用量尚未核实");
      return false;
    }
    if (resume && current?.status === "blocked" && !resume[1]?.trim()) {
      setError("请先补充缺失条件");
      return false;
    }
    if (control && !current) {
      setError("当前没有自主目标");
      return false;
    }
    if (!control && current) {
      setError("请先结束当前自主目标");
      return false;
    }
    const budget = Number(limit);
    if ((!control && limit) || raise) {
      if (!Number.isInteger(budget) || budget <= (current?.budget ?? 0) || budget > 1e12) {
        setError("请输入更高的正整数总额度（最多 1 万亿 Token）");
        return false;
      }
    }
    const version = generation.current;
    setBusy(true);
    setError("");
    try {
      if (!control && retry.current?.text !== text) retry.current = { text, id: crypto.randomUUID() };
      let goal: Goal;
      if (control && current) {
        if (raise) goal = await api.raiseGoalBudget(sessionId, current.id, budget);
        else if (resume) goal = await api.resumeGoal(sessionId, current.id, resume[1]?.trim());
        else if (text === "pause") goal = await api.pauseGoal(sessionId, current.id);
        else goal = await api.cancelGoal(sessionId, current.id);
      } else {
        goal = limit
          ? await api.createGoal(sessionId, text, retry.current!.id, budget)
          : await api.createGoal(sessionId, text, retry.current!.id);
      }
      if (generation.current !== version) return false;
      retry.current = null;
      setLimit("");
      setSnapshot({ sessionId, goals: [goal, ...goals.filter((item) => item.id !== goal.id)] });
      return true;
    } catch {
      if (generation.current === version) setError("目标操作失败，请检查当前状态后重试");
      return false;
    } finally {
      if (generation.current === version) setBusy(false);
    }
  }

  return { current, history: goals?.filter(ended), limit, setLimit, busy, error, submit };
}

function GoalDetails({ goal }: { goal: Goal }) {
  const { progress, report } = goal;
  return (
    <div className="goal-details">
      {goal.notice && <div role="status">{goal.notice}</div>}
      {goal.retry_in_seconds != null && (
        <div role="status">
          第 {goal.retry_attempt ?? 1} 次重试 · 剩余 {goal.retry_in_seconds} 秒
        </div>
      )}
      <div>团队累计 {goal.used ?? 0} / {goal.budget ?? "不限"} Token
        {goal.budget && (goal.used ?? 0) >= goal.budget &&
          ` · 额度耗尽（超出 ${(goal.used ?? 0) - goal.budget} Token）`}
      </div>
      {!!goal.waiting_for?.length && <div>等待：{goal.waiting_for.join("、")}</div>}
      {!!goal.previous_objectives?.length && (
        <details>
          <summary>修订记录 · 当前第 {goal.revision} 版</summary>
          {goal.previous_objectives.map((text, index) => (
            <div key={index}>第 {index + 1} 版 · {text}</div>
          ))}
        </details>
      )}
      {progress?.at(-1) && <div>{progress.at(-1)}</div>}
      {progress && progress.length > 1 && (
        <details><summary>此前进展</summary>
          {progress.slice(0, -1).map((item) => <div key={item}>{item}</div>)}
        </details>
      )}
      {report?.partial_results && <div>部分成果：{report.partial_results}</div>}
      {report?.attempts && <div>已尝试：{report.attempts}</div>}
      {report?.supplement && <div>已补充：{report.supplement}</div>}
      {!report?.supplement && report?.missing && <div>仍需：{report.missing}</div>}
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

function GoalAction({ goal, busy, submit }: {
  goal: Goal;
  busy: boolean;
  submit: (command: string) => Promise<boolean>;
}) {
  const [supplement, setSupplement] = useState("");
  const blocked = goal.status === "blocked";
  if (!blocked && goal.status !== "paused") {
    return <button className="btn btn-sm" disabled={busy} onClick={() => void submit("pause")}>暂停目标</button>;
  }
  return (
    <>
      {blocked && <input aria-label="补充条件" placeholder="补充条件" value={supplement}
        onChange={(event) => setSupplement(event.target.value)} />}
      <button className="btn btn-sm" disabled={busy || (goal.used ?? 0) >= (goal.budget ?? Infinity) || (blocked && !supplement.trim())}
        onClick={() => void submit(blocked ? `resume ${supplement.trim()}` : "resume")}>
        恢复目标
      </button>
    </>
  );
}

export function GoalBar({ goals, readOnly, onSet }: {
  goals: ReturnType<typeof useGoals>;
  readOnly: boolean;
  onSet: () => void;
}) {
  const { current, history, limit, setLimit, error, busy, submit } = goals;
  if (!history && !error) return null;
  if (readOnly && !current && !history?.length && !error) return null;
  return (
    <section className="goal-bar" aria-label="自主目标">
      {current ? (
        <div className="goal-row">
          <strong>自主目标 · {labels[current.status]}</strong>
          <span>{current.objective}</span>
          {!readOnly && !current.usage_unresolved && <GoalAction key={current.id + current.status} goal={current} busy={busy} submit={submit} />}
          {!readOnly && (
            <button className="btn btn-sm" disabled={busy} onClick={() => void submit("cancel")}>
              取消目标
            </button>
          )}
        </div>
      ) : !readOnly && history && (
        <button className="btn btn-sm" disabled={busy} onClick={onSet}>设置自主目标</button>
      )}
      {!readOnly && history && !current?.usage_unresolved && (
        <div className="goal-row">
          <label>{current ? "新总额度" : "Token 总额度（可选）"}
            <input type="number" min="1" max="1000000000000" value={limit}
              disabled={busy} onChange={(event) => setLimit(event.target.value)} />
          </label>
          {current && <button className="btn btn-sm" disabled={busy || !limit}
            onClick={() => void submit("", true)}>追加额度</button>}
        </div>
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
