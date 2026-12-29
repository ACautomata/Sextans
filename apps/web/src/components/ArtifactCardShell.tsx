import type { ReactNode } from "react";
import type { ArtifactStatus } from "@sextans/api-client";
import { artifactKindLabel, artifactStatusLabel, displayTitle } from "../domain";

export interface ArtifactCardShellProps {
  kind: string;
  title: string;
  titleEditor?: ReactNode;
  status: ArtifactStatus;
  children?: ReactNode;
  revision?: ReactNode;
  validation?: ReactNode;
  footer?: ReactNode;
  confirmable?: boolean;
  editable?: boolean;
  busy?: boolean;
  editing?: boolean;
  saving?: boolean;
  readOnly?: boolean;
  editError?: string | null;
  onConfirm?: () => void;
  onEdit?: () => void;
  onReject?: () => void;
  onSaveEdit?: () => void;
  onCancelEdit?: () => void;
}

export function ArtifactCardShell({
  kind,
  title,
  titleEditor,
  status,
  children,
  revision,
  validation,
  footer,
  confirmable = true,
  editable = true,
  busy = false,
  editing = false,
  saving = false,
  readOnly = false,
  editError = null,
  onConfirm,
  onEdit,
  onReject,
  onSaveEdit,
  onCancelEdit,
}: ArtifactCardShellProps) {
  const pending = status === "pending_review" && !readOnly && confirmable;
  return (
    <article className="msg msg-artifact">
      <div className={`artifact-card status-${status}`}>
        {revision}
        <header className="artifact-head">
          <div>
            <div className="artifact-kicker">{artifactKindLabel(kind)}</div>
            {titleEditor ?? <h2 className="artifact-title">{displayTitle(title)}</h2>}
          </div>
          <span className="artifact-status">{artifactStatusLabel(status)}</span>
        </header>
        {validation}
        {children && <div className="artifact-body">{children}</div>}
        {pending && !editing && (
          <div className="artifact-actions">
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={busy}
              onClick={onConfirm}
            >
              确认产物
            </button>
            {editable && (
              <button type="button" className="btn btn-sm" disabled={busy} onClick={onEdit}>
                编辑产物
              </button>
            )}
            <button
              type="button"
              className="btn btn-danger btn-sm"
              disabled={busy}
              onClick={onReject}
            >
              拒绝产物
            </button>
          </div>
        )}
        {pending && editing && (
          <div className="artifact-actions">
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={busy || saving}
              onClick={onSaveEdit}
            >
              保存修改
            </button>
            <button type="button" className="btn btn-sm" disabled={saving} onClick={onCancelEdit}>
              取消编辑
            </button>
          </div>
        )}
        {editError && (
          <div className="artifact-note danger" role="alert">
            {editError}
          </div>
        )}
        {footer}
        {readOnly && <div className="artifact-note">来自上级会话，只读</div>}
      </div>
    </article>
  );
}
