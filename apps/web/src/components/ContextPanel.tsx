import type { Artifact, HandoffList, Message, Session } from "@sextans/api-client";
import {
  artifactStatusLabel,
  capabilityLabel,
  collectArtifactRefs,
  collectCapabilities,
  handoffStatusLabel,
} from "../domain";

export function ContextPanel({
  session,
  sessions,
  messages,
  artifacts: artifactRecords = [],
  activeSkills,
  handoffs = null,
}: {
  session: Session | null;
  sessions: Session[];
  messages: Message[];
  artifacts?: Artifact[];
  activeSkills?: string[];
  handoffs?: HandoffList | null;
}) {
  const capabilities = activeSkills ?? collectCapabilities(messages);
  const artifacts = collectArtifactRefs(messages);
  const parent = session?.parent_session_id
    ? sessions.find((candidate) => candidate.id === session.parent_session_id) ?? null
    : null;
  const children = session
    ? sessions.filter((candidate) => candidate.parent_session_id === session.id)
    : [];
  const hasHandoffs = parent !== null || children.length > 0;
  const sessionTitle = (id: string | null | undefined, fallback: string) => {
    if (!id) return fallback;
    return sessions.find((candidate) => candidate.id === id)?.title ?? fallback;
  };
  const handoffRecords = handoffs
    ? [
        ...(handoffs.incoming
          ? [
              {
                key: `in-${handoffs.incoming.handoff_id}`,
                text: `来自上级会话「${sessionTitle(
                  handoffs.incoming.from_session_id,
                  "上级会话",
                )}」`,
                detail: handoffs.incoming.prompt,
                status: handoffs.incoming.status,
              },
            ]
          : []),
        ...handoffs.handoffs.map((doc) => ({
          key: `out-${doc.handoff_id}`,
          text: `→ 下游会话「${sessionTitle(doc.to_session_id, "新会话")}」`,
          detail: doc.prompt,
          status: doc.status,
        })),
      ]
    : [];

  return (
    <aside className="context-pane" aria-label="上下文面板">
      <h2 className="pane-title">上下文面板</h2>

      <section className="ctx-block">
        <h3 className="ctx-label">已启用能力</h3>
        {capabilities.length === 0 ? (
          <p className="ctx-empty">暂无已启用能力</p>
        ) : (
          <div className="chip-row">
            {capabilities.map((capability) => (
              <span className="chip chip-capability" key={capability}>
                {capabilityLabel(capability)}
              </span>
            ))}
          </div>
        )}
      </section>

      <section className="ctx-block">
        <h3 className="ctx-label">产物</h3>
        {artifactRecords.length > 0 ? (
          <ul className="ctx-list">
            {artifactRecords.map((artifact) => (
              <li className="ctx-item" key={artifact.id} title={artifact.id}>
                {artifact.title}
                <span className="ctx-meta">{artifactStatusLabel(artifact.status)}</span>
              </li>
            ))}
          </ul>
        ) : artifacts.length === 0 ? (
          <p className="ctx-empty">暂无产物</p>
        ) : (
          <ul className="ctx-list">
            {artifacts.map((ref, index) => (
              <li className="ctx-item" key={ref} title={ref}>
                产物 {index + 1}
                <span className="ctx-meta">{ref.slice(0, 8)}</span>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="ctx-block">
        <h3 className="ctx-label">交接记录</h3>
        {handoffs ? (
          handoffRecords.length === 0 ? (
            <p className="ctx-empty">暂无交接记录</p>
          ) : (
            <ul className="ctx-list">
              {handoffRecords.map((record) => (
                <li className="ctx-item" key={record.key}>
                  {record.text}
                  <span className="ctx-meta">{handoffStatusLabel(record.status)}</span>
                  {record.detail && <span className="ctx-handoff-prompt">{record.detail}</span>}
                </li>
              ))}
            </ul>
          )
        ) : !hasHandoffs ? (
          <p className="ctx-empty">暂无交接记录</p>
        ) : (
          <ul className="ctx-list">
            {parent && (
              <li className="ctx-item">来自上级会话「{parent.title ?? "新会话"}」</li>
            )}
            {children.map((child) => (
              <li className="ctx-item" key={child.id}>
                → 下游会话「{child.title ?? "新会话"}」
              </li>
            ))}
          </ul>
        )}
      </section>
    </aside>
  );
}
