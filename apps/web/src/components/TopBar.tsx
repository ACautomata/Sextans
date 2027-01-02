import type { Session, User } from "@sextans/api-client";
import {
  displayTitle,
  sessionWriteAccess,
  userRoleLabel,
  writeAccessReason,
} from "../domain";

function toggleReviewLabel(session: Session): string {
  return session.review_mode === "manual" ? "切换为自动审核" : "切换为手动审核";
}

export function TopBar({
  session,
  user,
  onToggleReviewMode,
}: {
  session: Session | null;
  user: User;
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
          {session ? "研发任务" : "未选择会话"}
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
        {!access.canWrite && session && <span className="readonly-badge">只读</span>}
        <span className="role-badge">{userRoleLabel(user.role)}</span>
        <span className="user-pill">{user.display_name ?? user.username}</span>
      </div>
    </header>
  );
}
