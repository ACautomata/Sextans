import type { Session, User } from "@sextans/api-client";
import {
  canHandoff,
  displayTitle,
  handoffTargetLabel,
  sessionKindLabel,
  sessionWriteAccess,
  stageLabel,
  userRoleLabel,
  writeAccessReason,
} from "../domain";

function handoffBlockReason(session: Session | null): string {
  if (!session) return "请先选择会话";
  if (session.status === "archived") return "已归档会话只读";
  if (session.status !== "active") return "会话初始化中";
  if (session.depth >= 2) return "已达最大层级 3";
  return "已是最后一个阶段";
}

export function HandoffButton({
  session,
  onHandoff,
}: {
  session: Session | null;
  onHandoff?: () => void;
}) {
  const allowed = canHandoff(session);
  const target = handoffTargetLabel(session);
  if (session?.kind === "research_task") return null;
  if (session?.kind === "legacy_stage") return null;
  if (!allowed || !target) {
    return (
      <button type="button" className="btn handoff-btn" disabled title={handoffBlockReason(session)}>
        交接
      </button>
    );
  }
  return (
    <button type="button" className="btn handoff-btn" onClick={onHandoff}>
      交接至{target}
    </button>
  );
}

function toggleReviewLabel(session: Session): string {
  return session.review_mode === "manual" ? "切换为自动审核" : "切换为手动审核";
}

export function TopBar({
  session,
  user,
  onHandoff,
  onToggleReviewMode,
}: {
  session: Session | null;
  user: User;
  onHandoff?: () => void;
  onToggleReviewMode?: () => void;
}) {
  const access = sessionWriteAccess(session, user);
  const readOnlyReason = access.reason === "viewer"
    ? "查看者只读，可浏览任务与证据"
    : access.reason === "not_owner"
      ? "仅任务所有者可操作，管理员只读查看"
      : writeAccessReason(access);
  return (
    <header className="topbar">
      <span className="wordmark">
        <span className="wordmark-name">LISHEN</span>
        <span className="wordmark-sub">电池化工智能工作台</span>
      </span>
      <div className="topbar-center">
        <span className="stage-badge">
          {session
            ? session.kind === "research_task"
              ? sessionKindLabel(session)
              : (
                <>
                  {sessionKindLabel(session)}
                  <span>{stageLabel(session.stage)}</span>
                </>
              )
            : "未选择会话"}
        </span>
        <h1 className="topbar-title">{displayTitle(session?.title ?? "新会话")}</h1>
      </div>
      <div className="topbar-right">
        {session && onToggleReviewMode && (
          <button
            type="button"
            className="btn review-mode-btn"
            onClick={onToggleReviewMode}
            disabled={!access.canWrite}
            title={access.canWrite ? toggleReviewLabel(session) : readOnlyReason}
          >
            {toggleReviewLabel(session)}
          </button>
        )}
        <HandoffButton session={session} onHandoff={onHandoff} />
        {!access.canWrite && session && <span className="readonly-badge">只读</span>}
        <span className="role-badge">{userRoleLabel(user.role)}</span>
        <span className="user-pill">{user.display_name ?? user.username}</span>
      </div>
    </header>
  );
}
