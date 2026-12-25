import { useState, type ReactNode } from "react";
import {
  artifactKindLabel,
  artifactStatusLabel,
  capabilityLabel,
  queryLabel,
  reviewDecisionLabel,
  serviceLabel,
  queryOutcomeLabel,
  validationScopeText,
  validationView,
} from "../domain";

export interface EvidenceItem {
  title: string;
  source: string;
  score?: number;
  snippet?: string;
}

export interface ResultTable {
  columns: string[];
  rows: Array<Array<string | number>>;
}

export type QueryStatus = "running" | "done" | "error";

const QUERY_STATUS_LABELS: Record<QueryStatus, string> = {
  running: "运行中",
  done: "完成",
  error: "失败",
};

export function UserInstructionBlock({ children }: { children: ReactNode }) {
  return (
    <article className="msg msg-user">
      <div className="user-instruction">
        <span className="msg-kicker">用户指令</span>
        <div className="user-instruction-text">{children}</div>
      </div>
    </article>
  );
}

export function AssistantReply({
  children,
  streaming = false,
  cancelled = false,
}: {
  children: ReactNode;
  streaming?: boolean;
  cancelled?: boolean;
}) {
  const classes = ["msg", "msg-assistant"];
  if (streaming) classes.push("streaming");
  if (cancelled) classes.push("cancelled");
  return (
    <article className={classes.join(" ")}>
      <span className="assistant-avatar" aria-hidden="true">
        助
      </span>
      <div className="assistant-text">
        {children}
        {cancelled && <span className="assistant-note">已停止生成</span>}
      </div>
    </article>
  );
}

export function SystemNote({ children }: { children: ReactNode }) {
  return (
    <article className="msg msg-system">
      <p>{children}</p>
    </article>
  );
}

export function EvidenceList({ evidence }: { evidence: EvidenceItem[] }) {
  return (
    <div className="evidence-list">
      {evidence.map((item, index) => (
        <div className="evidence-item" key={`${item.title}-${index}`}>
          {typeof item.score === "number" && (
            <span className="evidence-score">{item.score.toFixed(2)}</span>
          )}
          <div className="evidence-body">
            <div className="evidence-title">{item.title}</div>
            <div className="evidence-source">{item.source}</div>
            {item.snippet && <div className="evidence-snippet">{item.snippet}</div>}
          </div>
        </div>
      ))}
    </div>
  );
}

export function ResultTableView({ table }: { table: ResultTable }) {
  return (
    <table className="result-table">
      <thead>
        <tr>
          {table.columns.map((column) => (
            <th key={column}>{column}</th>
          ))}
        </tr>
      </thead>
      <tbody>
        {table.rows.map((row, rowIndex) => (
          <tr key={rowIndex}>
            {row.map((cell, cellIndex) => (
              <td key={cellIndex}>{cell}</td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export interface QueryRecordProps {
  service: string;
  query: string;
  status?: QueryStatus;
  duration?: string;
  summary?: string;
  params?: unknown;
  output?: unknown;
  evidence?: EvidenceItem[];
  table?: ResultTable;
  defaultOpen?: boolean;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function QueryRecord({
  service,
  query,
  status = "done",
  duration,
  summary,
  params,
  output,
  evidence,
  table,
  defaultOpen = false,
}: QueryRecordProps) {
  const [open, setOpen] = useState(defaultOpen);
  const hasBody = params !== undefined || output !== undefined || (evidence && evidence.length > 0) || table;
  const validation = isRecord(output) ? output.validation : undefined;
  const outcome = queryOutcomeLabel(output);
  const validationDetails = validationView(validation);
  const callState = isRecord(output)
    ? output.ok === false
      ? "领域服务调用未成功"
      : "领域服务调用成功"
    : null;
  const scopeText = validationScopeText(validation);
  return (
    <article className="msg msg-query">
      <div className="query-card">
        <button
          type="button"
          className="query-head"
          aria-expanded={open}
          onClick={() => setOpen((current) => !current)}
          disabled={!hasBody}
        >
          <span className="query-chevron" aria-hidden="true">
            {open ? "▾" : "▸"}
          </span>
          <span className="service-badge">{serviceLabel(service)}</span>
          <span className="query-name">{queryLabel(query)}</span>
          <span className={`query-status ${status}`}>{QUERY_STATUS_LABELS[status]}</span>
          {duration && <span className="query-duration">{duration}</span>}
        </button>
        {callState && <div className="query-call-state">{callState}</div>}
        {outcome && <div className="query-validation-outcome">{outcome}</div>}
        {validationDetails?.uncovered && (
          <div className="query-uncovered" role="status">
            规则未覆盖：无已编码覆盖，不能视为通过
          </div>
        )}
        {validationDetails && validationDetails.covered.length > 0 && (
          <div className="query-scope-note">核验结果仅适用于当前已编码规则范围</div>
        )}
        {validationDetails && (
          validationDetails.violations.length > 0 ||
          validationDetails.warnings.length > 0 ||
          validationDetails.indeterminate.length > 0
        ) && (
          <ul className="query-validation-issues">
            {validationDetails.violations.map((message, index) => (
              <li className="issue-violation" key={`violation-${index}`}>未通过：{message}</li>
            ))}
            {validationDetails.warnings.map((message, index) => (
              <li className="issue-warning" key={`warning-${index}`}>提示：{message}</li>
            ))}
            {validationDetails.indeterminate.map((message, index) => (
              <li className="issue-indeterminate" key={`indeterminate-${index}`}>无法判定：{message}</li>
            ))}
          </ul>
        )}
        {scopeText && (
          <details className="query-validation-scope">
            <summary>核验范围与依据</summary>
            <pre>{scopeText}</pre>
          </details>
        )}
        {summary && <p className="query-summary">{summary}</p>}
        {open && hasBody && (
          <div className="query-body">
            {params !== undefined && (
              <section className="query-section">
                <h3 className="section-label">参数</h3>
                <pre className="code-block">{JSON.stringify(params, null, 2)}</pre>
              </section>
            )}
            {evidence && evidence.length > 0 && (
              <section className="query-section">
                <h3 className="section-label">文献依据</h3>
                <EvidenceList evidence={evidence} />
              </section>
            )}
            {table && (
              <section className="query-section">
                <h3 className="section-label">结果</h3>
                <ResultTableView table={table} />
              </section>
            )}
          </div>
        )}
      </div>
    </article>
  );
}

export function ReviewBar({
  decision,
  reason,
}: {
  decision: "allow" | "escalate" | "deny";
  reason: string;
}) {
  return (
    <article className="msg msg-review">
      <div className={`review-bar ${decision}`} role="status">
        <span className="review-tag">自动审核 · {reviewDecisionLabel(decision)}</span>
        <span className="review-reason">{reason}</span>
      </div>
    </article>
  );
}

export interface HumanConfirmCardProps {
  title: string;
  detail: string;
  status?: "pending" | "approved" | "rejected";
  resolvedBy?: string;
  onConfirm?: () => void;
  onEdit?: () => void;
  onReject?: () => void;
}

export function HumanConfirmCard({
  title,
  detail,
  status = "pending",
  resolvedBy,
  onConfirm,
  onEdit,
  onReject,
}: HumanConfirmCardProps) {
  const pending = status === "pending";
  const resolvedLabel = status === "approved" ? "已确认" : "已拒绝";
  return (
    <article className="msg msg-confirm">
      <div className={`confirm-card ${status}`}>
        <div className="confirm-title">需要您确认：{title}</div>
        <div className="confirm-detail">{detail}</div>
        {pending ? (
          <div className="confirm-actions">
            <button type="button" className="btn btn-primary btn-sm" onClick={onConfirm}>
              确认
            </button>
            <button type="button" className="btn btn-sm" onClick={onEdit}>
              编辑参数
            </button>
            <button type="button" className="btn btn-danger btn-sm" onClick={onReject}>
              拒绝
            </button>
          </div>
        ) : (
          <div className="confirm-resolved">
            {resolvedBy ? `${resolvedLabel} · ${resolvedBy}` : resolvedLabel}
          </div>
        )}
      </div>
    </article>
  );
}

export interface ArtifactCardProps {
  kind: string;
  title: string;
  status?: "pending_review" | "approved" | "rejected";
  children?: ReactNode;
  onConfirm?: () => void;
  onEdit?: () => void;
  onReject?: () => void;
  readOnly?: boolean;
}

export function ArtifactCard({
  kind,
  title,
  status = "pending_review",
  children,
  onConfirm,
  onEdit,
  onReject,
  readOnly = false,
}: ArtifactCardProps) {
  const pending = status === "pending_review" && !readOnly;
  return (
    <article className="msg msg-artifact">
      <div className={`artifact-card status-${status}`}>
        <header className="artifact-head">
          <div>
            <div className="artifact-kicker">产物 · {artifactKindLabel(kind)}</div>
            <h2 className="artifact-title">{title}</h2>
          </div>
          <span className="artifact-status">{artifactStatusLabel(status)}</span>
        </header>
        {children && <div className="artifact-body">{children}</div>}
        {pending && (
          <div className="artifact-actions">
            <button type="button" className="btn btn-primary btn-sm" onClick={onConfirm}>
              确认
            </button>
            <button type="button" className="btn btn-sm" onClick={onEdit}>
              编辑
            </button>
            <button type="button" className="btn btn-danger btn-sm" onClick={onReject}>
              拒绝
            </button>
          </div>
        )}
        {readOnly && <div className="artifact-note">来自上级会话 · 只读</div>}
        {!readOnly && status === "approved" && (
          <div className="artifact-note">已确认 · 可作为计划与后续产物的依据</div>
        )}
        {!readOnly && status === "rejected" && (
          <div className="artifact-note danger">已拒绝 · 不会进入下游</div>
        )}
      </div>
    </article>
  );
}

export interface HandoffDocumentCardProps {
  fromTitle: string;
  summary: string;
  artifactRefs?: string[];
  suggestedCapabilities?: string[];
}

export function HandoffDocumentCard({
  fromTitle,
  summary,
  artifactRefs = [],
  suggestedCapabilities = [],
}: HandoffDocumentCardProps) {
  return (
    <article className="msg msg-handoff">
      <div className="handoff-card">
        <div className="handoff-kicker">交接文档 · 来自「{fromTitle}」</div>
        <p className="handoff-summary">{summary}</p>
        {(artifactRefs.length > 0 || suggestedCapabilities.length > 0) && (
          <div className="handoff-meta">
            {artifactRefs.length > 0 && (
              <span className="chip">引用产物：{artifactRefs.join("、")}</span>
            )}
            {suggestedCapabilities.map((capability) => (
              <span className="chip chip-capability" key={capability}>
                {capabilityLabel(capability)}
              </span>
            ))}
          </div>
        )}
      </div>
    </article>
  );
}
