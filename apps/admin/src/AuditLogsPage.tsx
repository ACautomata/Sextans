import { type FormEvent, useEffect, useState } from "react";
import type { AdminApiClient, AdminAuditLogQuery, AuditEntry } from "@sextans/admin-api-client";
import {
  AUDIT_ACTION_OPTIONS,
  AUDIT_OUTCOME_OPTIONS,
  AUDIT_RESOURCE_OPTIONS,
  auditActionLabel,
  auditOutcomeLabel,
  auditTargetLabel,
  formatAuditTimestamp,
} from "./auditLogPresentation";
import { adminErrorMessage } from "./errorMessage";

export const AUDIT_LOG_PAGE_SIZE = 20;

export type AuditLogsApi = Pick<AdminApiClient, "listAuditLogs">;

interface AuditLogsPageProps {
  api: AuditLogsApi;
  onBack: () => void;
  onLogout: () => Promise<void>;
}

interface AuditLogFilters {
  action: string;
  resourceType: string;
  resourceId: string;
  outcome: string;
  from: string;
  to: string;
}

const EMPTY_FILTERS: AuditLogFilters = {
  action: "",
  resourceType: "",
  resourceId: "",
  outcome: "",
  from: "",
  to: "",
};

function errorMessage(error: unknown): string {
  return adminErrorMessage(error, "审计日志加载失败，请稍后重试");
}

function toIsoTimestamp(value: string): string | undefined {
  if (!value) return undefined;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return undefined;
  return date.toISOString();
}

function buildAuditLogQuery(filters: AuditLogFilters, offset: number): AdminAuditLogQuery {
  const query: AdminAuditLogQuery = { limit: AUDIT_LOG_PAGE_SIZE, offset };
  if (filters.action) query.action = filters.action;
  if (filters.resourceType) query.resourceType = filters.resourceType;
  const resourceId = filters.resourceId.trim();
  if (resourceId) query.resourceId = resourceId;
  if (filters.outcome) query.outcome = filters.outcome as AuditEntry["outcome"];
  const from = toIsoTimestamp(filters.from);
  if (from) query.from = from;
  const to = toIsoTimestamp(filters.to);
  if (to) query.to = to;
  return query;
}

export function AuditLogsPage({ api, onBack, onLogout }: AuditLogsPageProps) {
  const [draftAction, setDraftAction] = useState("");
  const [draftResourceType, setDraftResourceType] = useState("");
  const [draftResourceId, setDraftResourceId] = useState("");
  const [draftOutcome, setDraftOutcome] = useState("");
  const [draftFrom, setDraftFrom] = useState("");
  const [draftTo, setDraftTo] = useState("");
  const [filters, setFilters] = useState<AuditLogFilters>(EMPTY_FILTERS);
  const [offset, setOffset] = useState(0);
  const [entries, setEntries] = useState<AuditEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      setLoading(true);
      setError(null);
      try {
        const loaded = await api.listAuditLogs(buildAuditLogQuery(filters, offset));
        if (!cancelled) setEntries(loaded);
      } catch (loadError) {
        if (!cancelled) {
          setEntries([]);
          setError(errorMessage(loadError));
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    }
    void load();
    return () => {
      cancelled = true;
    };
  }, [api, filters, offset]);

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (draftFrom && draftTo && new Date(draftFrom).getTime() > new Date(draftTo).getTime()) {
      setError("开始时间不能晚于结束时间");
      return;
    }
    setOffset(0);
    setFilters({
      action: draftAction,
      resourceType: draftResourceType,
      resourceId: draftResourceId,
      outcome: draftOutcome,
      from: draftFrom,
      to: draftTo,
    });
  }

  function handleReset() {
    setDraftAction("");
    setDraftResourceType("");
    setDraftResourceId("");
    setDraftOutcome("");
    setDraftFrom("");
    setDraftTo("");
    setOffset(0);
    setFilters({ ...EMPTY_FILTERS });
  }

  const page = Math.floor(offset / AUDIT_LOG_PAGE_SIZE) + 1;
  const hasNextPage = entries.length === AUDIT_LOG_PAGE_SIZE;

  return (
    <main className="admin-shell admin-shell--wide">
      <div className="admin-header">
        <h1>审计日志</h1>
        <div className="admin-header-actions">
          <button className="admin-button admin-button--ghost" type="button" onClick={onBack}>
            返回管理端
          </button>
          <button
            className="admin-button admin-button--ghost"
            type="button"
            onClick={() => void onLogout()}
          >
            退出登录
          </button>
        </div>
      </div>
      <p>只读查看操作记录，可按动作类型、资源与结果筛选。</p>
      <form className="admin-filters" onSubmit={handleSubmit}>
        <label className="admin-field">
          动作类型
          <select value={draftAction} onChange={(event) => setDraftAction(event.target.value)}>
            <option value="">全部动作</option>
            {AUDIT_ACTION_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
        <label className="admin-field">
          资源类型
          <select
            value={draftResourceType}
            onChange={(event) => setDraftResourceType(event.target.value)}
          >
            <option value="">全部资源</option>
            {AUDIT_RESOURCE_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
        <label className="admin-field">
          资源编号
          <input
            value={draftResourceId}
            onChange={(event) => setDraftResourceId(event.target.value)}
            placeholder="例如：文档或语料库编号"
          />
        </label>
        <label className="admin-field">
          结果
          <select value={draftOutcome} onChange={(event) => setDraftOutcome(event.target.value)}>
            <option value="">全部结果</option>
            {AUDIT_OUTCOME_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
        <label className="admin-field">
          开始时间
          <input
            type="datetime-local"
            value={draftFrom}
            onChange={(event) => setDraftFrom(event.target.value)}
          />
        </label>
        <label className="admin-field">
          结束时间
          <input
            type="datetime-local"
            value={draftTo}
            onChange={(event) => setDraftTo(event.target.value)}
          />
        </label>
        <div className="admin-filter-actions">
          <button className="admin-button" type="submit">
            筛选
          </button>
          <button className="admin-button admin-button--ghost" type="button" onClick={handleReset}>
            重置
          </button>
        </div>
      </form>
      {error ? (
        <p className="admin-error" role="alert">
          {error}
        </p>
      ) : null}
      <div className="admin-table-wrap">
        <table className="admin-table">
          <thead>
            <tr>
              <th>时间</th>
              <th>操作者</th>
              <th>动作</th>
              <th>目标</th>
              <th>结果</th>
            </tr>
          </thead>
          <tbody>
            {loading && entries.length === 0 ? (
              <tr>
                <td colSpan={5}>正在加载审计日志…</td>
              </tr>
            ) : null}
            {!loading && entries.length === 0 && !error ? (
              <tr>
                <td colSpan={5}>暂无审计日志</td>
              </tr>
            ) : null}
            {entries.map((entry) => (
              <tr key={entry.id}>
                <td>{formatAuditTimestamp(entry.created_at)}</td>
                <td>{entry.actor_id ?? "—"}</td>
                <td>{auditActionLabel(entry.action)}</td>
                <td>{auditTargetLabel(entry)}</td>
                <td>{auditOutcomeLabel(entry.outcome)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="admin-pagination">
        <button
          className="admin-button admin-button--ghost"
          type="button"
          disabled={offset === 0 || loading}
          onClick={() => setOffset(Math.max(0, offset - AUDIT_LOG_PAGE_SIZE))}
        >
          上一页
        </button>
        <span>第 {page} 页</span>
        <button
          className="admin-button admin-button--ghost"
          type="button"
          disabled={!hasNextPage || loading}
          onClick={() => setOffset(offset + AUDIT_LOG_PAGE_SIZE)}
        >
          下一页
        </button>
      </div>
    </main>
  );
}
