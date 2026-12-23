import type { Session } from "@sextans/api-client";
import {
  STAGE_COLORS,
  buildLineage,
  sessionKindLabel,
  sessionStatusLabel,
  stageLabel,
  type LineageNode,
} from "../domain";

interface LineagePaneProps {
  sessions: Session[];
  activeId: string | null;
  onSelect: (sessionId: string) => void;
  onCreate: () => void;
  onLogout: () => void;
}

function relationLabel(node: Session, active: Session | null): string | null {
  if (!active) return null;
  if (node.id === active.id) return "当前会话";
  if (node.id === active.parent_session_id) return "上级会话";
  if (node.parent_session_id === active.id) return "下游会话";
  return null;
}

function LineageBranch({
  nodes,
  depth,
  active,
  onSelect,
}: {
  nodes: LineageNode[];
  depth: number;
  active: Session | null;
  onSelect: (sessionId: string) => void;
}) {
  return (
    <ul className="lineage-tree">
      {nodes.map(({ session, children }) => {
        const isActive = session.id === active?.id;
        const relation = relationLabel(session, active);
        const classes = ["lineage-node"];
        if (isActive) classes.push("current");
        if (session.status === "archived") classes.push("archived");
        return (
          <li key={session.id}>
            <button
              type="button"
              className={classes.join(" ")}
              aria-current={isActive ? "true" : undefined}
              style={{ paddingLeft: `${8 + depth * 14}px` }}
              onClick={() => onSelect(session.id)}
            >
              <span
                className="lineage-dot"
                style={{ background: (session.stage ? STAGE_COLORS[session.stage] : undefined) ?? "var(--blue)" }}
                aria-hidden="true"
              />
              <span className="lineage-text">
                <span className="lineage-title">{session.title ?? "新会话"}</span>
                <span className="lineage-meta">
                  {session.kind === "research_task"
                    ? sessionKindLabel(session)
                    : `${sessionKindLabel(session)} · ${stageLabel(session.stage)}`}
                  {" · "}
                  {sessionStatusLabel(session.status)}
                  {(session.read_only || session.kind === "legacy_stage") && session.status === "active"
                    ? " · 只读"
                    : ""}
                </span>
                {relation && <span className="lineage-relation">{relation}</span>}
                {children.length > 1 && <span className="lineage-relation">分叉</span>}
              </span>
            </button>
            {children.length > 0 && (
              <LineageBranch
                nodes={children}
                depth={depth + 1}
                active={active}
                onSelect={onSelect}
              />
            )}
          </li>
        );
      })}
    </ul>
  );
}

export function LineagePane({
  sessions,
  activeId,
  onSelect,
  onCreate,
  onLogout,
}: LineagePaneProps) {
  const active = sessions.find((session) => session.id === activeId) ?? null;
  const roots = buildLineage(sessions);
  return (
    <aside className="lineage-pane" aria-label="会话脉络">
      <div className="pane-head">
        <h2 className="pane-title">会话脉络</h2>
        <button type="button" className="btn btn-sm" onClick={onCreate}>
          新建研发任务
        </button>
      </div>
      {roots.length === 0 ? (
        <p className="ctx-empty">暂无研发任务</p>
      ) : (
        <LineageBranch nodes={roots} depth={0} active={active} onSelect={onSelect} />
      )}
      <div className="pane-foot">
        <p>研发任务持续对话 · 历史阶段会话只读</p>
        <button type="button" className="link-btn" onClick={onLogout}>
          退出登录
        </button>
      </div>
    </aside>
  );
}
