import type { ActivityEntry, ActivityKind } from "../stream";

const KIND_LABELS: Record<ActivityKind, string> = {
  team: "团队任务",
  teammate: "协作者",
  waiting: "等待",
  cancel: "取消",
  memory: "记忆",
  failure: "失败",
  tool: "工具调用",
  review: "人工确认",
};

function actorLabel(entry: ActivityEntry): string {
  if (entry.actorKind === "teammate") return `协作者 ${entry.actorId}`;
  if (entry.actorKind === "user") return "用户";
  if (entry.actorKind === "system") return "系统";
  return "主助手";
}

function ActivityCard({ entry }: { entry: ActivityEntry }) {
  const long = entry.detail.length > 180;
  const detail = long ? `${entry.detail.slice(0, 180)}…` : entry.detail;
  return (
    <article className={`activity-card activity-${entry.kind}`}>
      <div className="activity-head">
        <span className="activity-kind">{KIND_LABELS[entry.kind]}</span>
        <span className="activity-actor">{actorLabel(entry)}</span>
        <strong className="activity-title">{entry.title}</strong>
      </div>
      {entry.detail && (
        <p className="activity-detail" role={entry.kind === "failure" ? "alert" : undefined}>
          {detail}
        </p>
      )}
      <details className="activity-evidence">
        <summary>{long ? "展开完整记录与原始依据" : "查看原始依据"}</summary>
        {long && <pre className="activity-full-detail">{entry.detail}</pre>}
        <pre>{JSON.stringify(entry.raw, null, 2)}</pre>
      </details>
    </article>
  );
}

export function ActivityTimeline({
  activities,
  teammateStreaming,
}: {
  activities: ActivityEntry[];
  teammateStreaming: Record<string, string>;
}) {
  const streaming = Object.entries(teammateStreaming);
  if (activities.length === 0 && streaming.length === 0) return null;
  return (
    <section className="activity-timeline" aria-label="统一事件流">
      <h3 className="section-label">团队与过程动态</h3>
      {activities.map((entry) => (
        <ActivityCard key={entry.id} entry={entry} />
      ))}
      {streaming.map(([actorId, text]) => (
        <article className="msg msg-teammate streaming" key={`stream-${actorId}`}>
          <span className="msg-kicker">协作者 {actorId} 正在回复</span>
          <div className="collaborator-text">{text || "…"}</div>
        </article>
      ))}
    </section>
  );
}
