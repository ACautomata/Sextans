import type { Session } from "@sextans/api-client";
import {
  buildLineage,
  displayTitle,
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
  canCreate?: boolean;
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
              <span className="lineage-dot" aria-hidden="true" />
              <span className="lineage-text">
                <span className="lineage-title">{displayTitle(session.title ?? "新会话")}</span>
                <span className="lineage-meta">
                  {session.stage && <span>{stageLabel(session.stage)}</span>}
                  <span>{sessionStatusLabel(session.status)}</span>
                  {(session.read_only || session.kind === "legacy_stage") && session.status === "active" && (
                    <span>只读</span>
                  )}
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
  canCreate = true,
}: LineagePaneProps) {
  const active = sessions.find((session) => session.id === activeId) ?? null;
  const researchRoots = buildLineage(sessions.filter((session) => session.kind !== "legacy_stage"));
  const historical = sessions.filter((session) => session.kind === "legacy_stage");
  const historicalRoots = buildLineage(historical);
  return (
    <aside className="lineage-pane" aria-label="会话脉络">
      <div className="pane-head">
        <h2 className="pane-title">会话脉络</h2>
        {canCreate && (
          <button type="button" className="btn btn-sm" onClick={onCreate}>
            新建研发任务
          </button>
        )}
      </div>
      <section aria-label="研发任务与会话">
        <h3 className="ctx-label">研发任务</h3>
        {researchRoots.length === 0 ? (
          <p className="ctx-empty">暂无研发任务</p>
        ) : (
          <LineageBranch nodes={researchRoots} depth={0} active={active} onSelect={onSelect} />
        )}
      </section>
      {historicalRoots.length > 0 && (
        <section aria-label="历史阶段会话（只读）">
          <h3 className="ctx-label">历史阶段会话（只读）</h3>
          <LineageBranch nodes={historicalRoots} depth={0} active={active} onSelect={onSelect} />
        </section>
      )}
      <div className="pane-foot">
        <button type="button" className="link-btn" onClick={onLogout}>
          退出登录
        </button>
      </div>
    </aside>
  );
}
