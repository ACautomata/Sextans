import type { AuditEntry } from "@sextans/admin-api-client";

export const AUDIT_ACTION_LABELS: Record<string, string> = {
  "auth.login": "登录",
  "auth.login_failed": "登录失败",
  "auth.logout": "退出登录",
  "session.created": "创建研发任务",
  "session.archived": "归档研发任务",
  "message.sent": "发送消息",
  "run.stopped": "停止运行",
  "run.failed": "运行失败",
  "review.decided": "自动审核决定",
  "review.interrupt_requested": "发起人工确认",
  "review.interrupt_resolved": "处理人工确认",
  "tool_call.reviewed": "审核查询记录",
  "tool_call.completed": "完成查询记录",
  "artifact.created": "创建产物",
  "artifact.confirmed": "确认产物",
  "artifact.edited": "编辑产物",
  "artifact.rejected": "拒绝产物",
  "artifact.exported": "导出产物",
  "artifact.downloaded": "下载产物",
  "skill.activated": "启用能力",
  "skill.deactivated": "停用能力",
  "permission.denied": "拒绝访问",
  "admin.audit_viewed": "查看审计日志",
  "admin.document_ingested": "录入企业文档",
  "admin.document_retried": "重试企业文档",
  "admin.document_unpublished": "下架企业文档",
};

export const AUDIT_ACTION_OPTIONS = Object.entries(AUDIT_ACTION_LABELS).map(([value, label]) => ({
  value,
  label,
}));

export const AUDIT_OUTCOME_LABELS: Record<AuditEntry["outcome"], string> = {
  success: "成功",
  denied: "拒绝",
  error: "失败",
};

export const AUDIT_OUTCOME_OPTIONS = Object.entries(AUDIT_OUTCOME_LABELS).map(
  ([value, label]) => ({ value: value as AuditEntry["outcome"], label }),
);

export const AUDIT_RESOURCE_LABELS: Record<string, string> = {
  session: "研发任务",
  artifact: "产物",
  tool_call: "查询记录",
  admin_account: "管理员账号",
  audit_log: "审计日志",
  corpus: "语料库",
  document: "文档",
  user: "用户",
  endpoint: "接口",
};

export const AUDIT_RESOURCE_OPTIONS = Object.entries(AUDIT_RESOURCE_LABELS).map(
  ([value, label]) => ({ value, label }),
);

export function auditActionLabel(action: string): string {
  return AUDIT_ACTION_LABELS[action] ?? action;
}

export function auditOutcomeLabel(outcome: AuditEntry["outcome"]): string {
  return AUDIT_OUTCOME_LABELS[outcome] ?? outcome;
}

export function auditTargetLabel(entry: AuditEntry): string {
  const typeLabel = entry.resource_type
    ? (AUDIT_RESOURCE_LABELS[entry.resource_type] ?? entry.resource_type)
    : null;
  if (typeLabel && entry.resource_id) return `${typeLabel} · ${entry.resource_id}`;
  if (typeLabel) return typeLabel;
  return entry.resource_id ?? "—";
}

export function formatAuditTimestamp(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (part: number) => String(part).padStart(2, "0");
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  );
}
