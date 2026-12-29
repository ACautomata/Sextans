import { ApiError, type Artifact, type HandoffDocument, type LineageTreeNode, type Message, type RawArchiveStatus, type Session, type User } from "@sextans/api-client";

function retryHint(retryAfter: number | null, action = "重试"): string {
  return retryAfter && Number.isFinite(retryAfter) && retryAfter > 0
    ? `请 ${Math.ceil(retryAfter)} 秒后${action}`
    : action === "重试" ? "请稍后再试" : `请稍后${action}`;
}

export function limitMessage(code: unknown, retryAfter: number | null = null): string | null {
  if (code === "ACCOUNT_LOCKED") {
    return `登录失败次数过多，账号已暂时锁定，${retryHint(retryAfter)}`;
  }
  if (code === "RUNTIME_CAPACITY_EXCEEDED") {
    return `系统繁忙，运行容量已满，${retryHint(retryAfter, "查看任务状态")}`;
  }
  if (code === "RATE_LIMITED") return `操作过于频繁，${retryHint(retryAfter)}`;
  return null;
}

export function limitCode({ status, code, message }: ApiError): string {
  // Older control planes used RATE_LIMITED for all three cases.
  if (status === 429 && (!code || code === "INTERNAL" || code === "RATE_LIMITED")) {
    switch (message.trim().toLowerCase()) {
      case "account temporarily locked":
        return "ACCOUNT_LOCKED";
      case "too many concurrent runs":
      case "teammate capacity reached":
        return "RUNTIME_CAPACITY_EXCEEDED";
      case "too many requests":
        return "RATE_LIMITED";
    }
  }
  return code;
}

export function rateLimitedErrorMessage(error: unknown): string | null {
  if (!(error instanceof ApiError)) return null;
  const { status, message, retryAfter } = error;
  const hint = limitMessage(limitCode(error), retryAfter);
  if (hint || status !== 429) return hint;
  return /\p{Script=Han}/u.test(message) ? message : `暂时无法处理请求，${retryHint(retryAfter)}`;
}

export function apiErrorMessage(error: unknown, fallback: string): string {
  const rateLimited = rateLimitedErrorMessage(error);
  if (rateLimited) return rateLimited;
  if (error instanceof ApiError) return error.message || fallback;
  return fallback;
}

export function fallbackErrorMessage(error: unknown, fallback: string): string {
  return rateLimitedErrorMessage(error) ?? fallback;
}

export interface ArtifactFieldViolation {
  path: string;
  message: string;
}

export function artifactFieldViolation(error: unknown): ArtifactFieldViolation | null {
  if (!(error instanceof ApiError)) return null;
  const violations = error.details?.violations;
  if (!Array.isArray(violations)) return null;
  for (const candidate of violations) {
    if (!candidate || typeof candidate !== "object") continue;
    const record = candidate as Record<string, unknown>;
    const path = typeof record.path === "string" ? record.path.trim() : "";
    const message = typeof record.message === "string" ? record.message.trim() : "";
    if (path || message) return { path, message };
  }
  return null;
}

export function artifactFieldMessage(error: unknown): string | null {
  const violation = artifactFieldViolation(error);
  if (!violation) return null;
  if (violation.path && violation.message) return `${violation.path}：${violation.message}`;
  return violation.path || violation.message || null;
}

export const STAGE_ORDER = ["molecule", "formulation", "material"] as const;

export const STAGE_LABELS: Record<string, string> = {
  molecule: "分子筛查",
  formulation: "配方筛查",
  material: "实验材料编写",
};

export const CAPABILITY_LABELS: Record<string, string> = {
  molecule_screening: "分子筛查",
  formulation_screening: "配方筛查",
  formulation_rules: "配方规则校验",
  literature_search: "文献检索",
  material_writing: "实验材料撰写",
  "molecule-screening": "分子筛查",
  "literature-evidence": "文献检索",
  "formulation-screening": "配方筛查",
  "formulation-rules": "配方规则校验",
  "experiment-writing": "实验材料撰写",
  "experiment-templates": "实验模板",
  numerical_modeling: "数值建模与实验规划",
};

export const PROPERTY_LABELS: Record<string, string> = {
  molecular_weight: "分子量",
  homo_ev: "HOMO",
  lumo_ev: "LUMO",
  logp: "logP",
  tpsa: "TPSA",
  hbd: "HBD",
  hba: "HBA",
  rotatable_bonds: "可旋转键",
  heavy_atom_count: "重原子数",
};

export const SERVICE_LABELS: Record<string, string> = {
  knowledge: "知识库",
  "compound-library": "化合物库",
  compound: "化合物库",
  properties: "物性数据库",
  "molecule-properties": "物性数据库",
  formulation: "配方规则库",
  "formulation-rules": "配方规则库",
  templates: "实验模板库",
  "experiment-templates": "实验模板库",
  "sandbox-bash": "代码沙箱",
  numerics: "数值计算",
  planning: "实验规划",
};

export const QUERY_LABELS: Record<string, string> = {
  search_knowledge: "知识库检索",
  fetch_passage: "文献片段读取",
  list_corpora: "语料库列表",
  search_compounds: "化合物检索",
  get_compound: "化合物详情",
  compute_properties: "分子物性计算",
  rank_candidates: "候选排序",
  publish_ranked_candidates: "核验并发布分子",
  evaluate_molecule: "分子物性评估",
  validate_formulation: "配方规则校验",
  validate_and_publish_formulation: "核验并发布配方",
  find_similar_formulations: "相似配方检索",
  check_formulation_constraints: "配方约束校验",
  list_templates: "模板列表",
  render_experiment_plan: "实验方案生成",
  Bash: "草稿试跑",
  solve_model: "数值计算求解",
  get_run_result: "数值计算结果查询",
  submit_experiment_planning_report: "提交实验规划报告",
  validate_experiment_planning_report: "核验实验规划方案",
  search_experiment_planning_reports: "检索历史实验规划报告",
};

export const FORMULATION_ROLE_LABELS: Record<string, string> = {
  solvent: "溶剂",
  co_solvent: "共溶剂",
  additive: "添加剂",
  lithium_salt: "锂盐",
  electrolyte_salt: "电解质盐",
  binder: "粘结剂",
  conductive_agent: "导电剂",
  active_material: "活性材料",
};

export const PROCESS_PARAM_LABELS: Record<string, string> = {
  temperature_c: "温度（℃）",
  water_content_ppm: "水分（ppm）",
  flash_point_c: "闪点（℃）",
  mixing_time_min: "搅拌时间（分钟）",
  mixing_speed_rpm: "搅拌转速（rpm）",
  pressure_mpa: "压力（MPa）",
  ph: "pH",
};

export const RULE_CATEGORY_LABELS: Record<string, string> = {
  compatibility: "相容性",
  safety: "安全",
  cost: "成本",
  regulatory: "法规",
  ratio: "配比",
};

export const RULE_SEVERITY_LABELS: Record<string, string> = {
  error: "硬约束",
  warning: "提示",
};

export const SESSION_STATUS_LABELS: Record<string, string> = {
  initializing: "初始化中",
  initializing_failed: "初始化失败",
  active: "进行中",
  archived: "已归档",
};

export const ARTIFACT_KIND_LABELS: Record<string, string> = {
  molecule_candidates: "候选分子",
  formulation_candidates: "候选配方",
  experiment_plan: "实验方案",
  evidence_list: "证据列表",
  experiment_planning_report: "实验规划报告",
};

export const ARTIFACT_STATUS_LABELS: Record<string, string> = {
  pending_review: "待确认",
  approved: "已确认",
  rejected: "已拒绝",
};

export const REVIEW_DECISION_LABELS: Record<string, string> = {
  allow: "放行",
  escalate: "需您确认",
  deny: "拒绝",
};

export function stageLabel(stage: string | null): string {
  return stage ? (STAGE_LABELS[stage] ?? "阶段") : "研发任务";
}

export function sessionKindLabel(session: Session): string {
  return session.kind === "legacy_stage" ? "历史阶段会话" : "研发任务";
}

export function displayTitle(title: string): string {
  return title.replaceAll(" · ", "：");
}

export function actorLabel(actorId: string): string {
  return actorId === "main" ? "主助手" : actorId;
}

export function capabilityLabel(id: string): string {
  return CAPABILITY_LABELS[id] ?? "领域能力";
}

export function propertyLabel(id: string): string {
  return PROPERTY_LABELS[id] ?? id;
}

export function serviceLabel(id: string): string {
  return SERVICE_LABELS[id] ?? "领域服务";
}

export function queryLabel(id: string): string {
  return QUERY_LABELS[id] ?? "领域查询";
}

export function sessionStatusLabel(status: string): string {
  return SESSION_STATUS_LABELS[status] ?? "未知状态";
}

export function artifactKindLabel(kind: string): string {
  return ARTIFACT_KIND_LABELS[kind] ?? "产物";
}

export function artifactStatusLabel(status: string): string {
  return ARTIFACT_STATUS_LABELS[status] ?? "待确认";
}

export function reviewDecisionLabel(decision: string): string {
  return REVIEW_DECISION_LABELS[decision] ?? "需您确认";
}

export function formulationRoleLabel(role: string): string {
  return FORMULATION_ROLE_LABELS[role] ?? (role || "组分");
}

export function processParamLabel(key: string): string {
  return PROCESS_PARAM_LABELS[key] ?? key;
}

export function ruleCategoryLabel(category: string): string {
  return RULE_CATEGORY_LABELS[category] ?? category;
}

export function ruleSeverityLabel(severity: string): string {
  return RULE_SEVERITY_LABELS[severity] ?? severity;
}

export function formatRatio(ratio: number): string {
  const rounded = Math.round(ratio * 1000) / 10;
  return `${Number.isInteger(rounded) ? rounded.toFixed(0) : rounded.toFixed(1)}%`;
}

export function nextStage(stage: string | null): string | null {
  const index = STAGE_ORDER.indexOf(stage as (typeof STAGE_ORDER)[number]);
  if (index < 0 || index >= STAGE_ORDER.length - 1) return null;
  return STAGE_ORDER[index + 1];
}

export function handoffTargetLabel(session: Session | null): string | null {
  if (!session || session.kind !== "legacy_stage") return null;
  const next = nextStage(session.stage);
  return next ? stageLabel(next) : null;
}

export function canHandoff(session: Session | null): boolean {
  // Historical stage sessions are readable but cannot create further handoffs.
  if (!session || session.kind !== "legacy_stage" || isSessionReadOnly(session)) return false;
  if (session.status !== "active") return false;
  if (session.depth >= 2) return false;
  return nextStage(session.stage) !== null;
}

export function isSessionReadOnly(session: Session | null): boolean {
  if (!session) return false;
  return session.kind === "legacy_stage" || session.status === "archived" || session.read_only === true;
}

export type WriteAccessReason =
  | "viewer"
  | "not_owner"
  | "legacy_stage"
  | "archived"
  | "read_only"
  | "not_active";

export interface SessionWriteAccess {
  canWrite: boolean;
  reason: WriteAccessReason | null;
}

export function canCreateSession(user: User): boolean {
  return user.role === "admin" || user.role === "member";
}

export function userRoleLabel(role: string): string {
  if (role === "admin") return "管理员";
  if (role === "viewer") return "查看者";
  return "成员";
}

export function sessionWriteAccess(session: Session | null, user: User): SessionWriteAccess {
  if (!session) return { canWrite: false, reason: "not_active" };
  if (session.kind === "legacy_stage") return { canWrite: false, reason: "legacy_stage" };
  if (session.status === "archived") return { canWrite: false, reason: "archived" };
  if (session.read_only === true) return { canWrite: false, reason: "read_only" };
  if (!canCreateSession(user)) return { canWrite: false, reason: "viewer" };
  if (session.tenant_id !== user.tenant_id || session.user_id !== user.id) {
    return { canWrite: false, reason: "not_owner" };
  }
  if (session.status !== "active") return { canWrite: false, reason: "not_active" };
  return { canWrite: true, reason: null };
}

export function writeAccessReason(access: SessionWriteAccess): string {
  switch (access.reason) {
    case "legacy_stage":
      return "历史阶段会话只读，可浏览消息、脉络、交接与产物";
    case "archived":
      return "归档会话只读";
    case "read_only":
      return "上级会话只读";
    case "viewer":
      return "查看者只读，可浏览任务、证据与团队动态";
    case "not_owner":
      return "仅任务所有者可操作，管理员只读查看";
    case "not_active":
      return "会话初始化中";
    default:
      return "";
  }
}

export const HANDOFF_STATUS_LABELS: Record<string, string> = {
  draft: "草稿",
  confirmed: "已确认",
  failed: "失败",
};

export function handoffStatusLabel(status: string): string {
  return HANDOFF_STATUS_LABELS[status] ?? "草稿";
}

export function flattenLineage(roots: LineageTreeNode[]): Session[] {
  const sessions: Session[] = [];
  const visit = (nodes: LineageTreeNode[]) => {
    for (const node of nodes) {
      const { children, ...session } = node;
      sessions.push(session);
      visit(children ?? []);
    }
  };
  visit(roots);
  return sessions;
}

export interface LineageNode {
  session: Session;
  children: LineageNode[];
}

function compareSessions(a: Session, b: Session): number {
  if (a.created_at !== b.created_at) return a.created_at < b.created_at ? -1 : 1;
  return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
}

export function buildLineage(sessions: Session[]): LineageNode[] {
  const ordered = [...sessions].sort(compareSessions);
  const nodes = new Map<string, LineageNode>();
  for (const session of ordered) {
    nodes.set(session.id, { session, children: [] });
  }
  const roots: LineageNode[] = [];
  for (const session of ordered) {
    const node = nodes.get(session.id)!;
    const parent = session.parent_session_id ? nodes.get(session.parent_session_id) : undefined;
    if (parent) {
      parent.children.push(node);
    } else {
      roots.push(node);
    }
  }
  return roots;
}

function activationAction(activation: unknown): string | null {
  if (activation && typeof activation === "object") {
    const action = (activation as Record<string, unknown>).action;
    if (typeof action === "string") return action;
  }
  return null;
}

function activationId(activation: unknown): string | null {
  if (typeof activation === "string") return activation;
  if (activation && typeof activation === "object") {
    const record = activation as Record<string, unknown>;
    for (const key of ["skill_id", "skill", "capability", "name", "id"]) {
      const value = record[key];
      if (typeof value === "string" && value.length > 0) return value;
    }
  }
  return null;
}

export function collectCapabilities(messages: Message[]): string[] {
  const active: string[] = [];
  for (const message of messages) {
    for (const activation of message.skill_activations ?? []) {
      const id = activationId(activation);
      if (!id) continue;
      if (activationAction(activation) === "deactivated") {
        const index = active.indexOf(id);
        if (index >= 0) active.splice(index, 1);
      } else if (!active.includes(id)) {
        active.push(id);
      }
    }
  }
  return active;
}

export function collectArtifactRefs(messages: Message[]): string[] {
  const seen = new Set<string>();
  for (const message of messages) {
    for (const ref of message.artifact_refs ?? []) {
      seen.add(ref);
    }
  }
  return [...seen];
}

export interface HandoffPayloadItem {
  key: string;
  label: string;
  detail: string;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function asArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function textOf(value: unknown): string {
  return typeof value === "string" ? value : value === undefined || value === null ? "" : String(value);
}

export function handoffPayloadItems(draft: HandoffDocument): HandoffPayloadItem[] {
  if (draft.from_stage === "molecule" && draft.to_stage === "formulation") {
    return asArray(draft.payload.candidates).map((raw, index) => {
      const item = asRecord(raw) ?? {};
      const name = textOf(item.name) || textOf(item.molecule_id) || "候选分子";
      const moleculeId = textOf(item.molecule_id);
      const rationale = textOf(item.rationale);
      return {
        key: `candidate-${index}`,
        label: moleculeId ? `${name}（${moleculeId}）` : name,
        detail: rationale,
      };
    });
  }
  if (draft.from_stage === "formulation" && draft.to_stage === "material") {
    const formulation = asRecord(draft.payload.formulation) ?? {};
    return asArray(formulation.components).map((raw, index) => {
      const item = asRecord(raw) ?? {};
      const name = textOf(item.name) || "配方组分";
      const role = textOf(item.role);
      const ratio = textOf(item.ratio);
      const parts = [role, ratio ? `配比 ${ratio}` : ""].filter(Boolean);
      return {
        key: `component-${index}`,
        label: name,
        detail: parts.join("，"),
      };
    });
  }
  return [];
}

export function buildHandoffPayload(
  draft: HandoffDocument,
  selectedKeys: string[],
): Record<string, unknown> {
  const selected = new Set(selectedKeys);
  if (draft.from_stage === "molecule" && draft.to_stage === "formulation") {
    const candidates = asArray(draft.payload.candidates).filter((_raw, index) =>
      selected.has(`candidate-${index}`),
    );
    return { ...draft.payload, candidates };
  }
  if (draft.from_stage === "formulation" && draft.to_stage === "material") {
    const formulation = asRecord(draft.payload.formulation) ?? {};
    const components = asArray(formulation.components).filter((_raw, index) =>
      selected.has(`component-${index}`),
    );
    return { ...draft.payload, formulation: { ...formulation, components } };
  }
  return draft.payload;
}

export function handoffPayloadSummary(draft: HandoffDocument): string {
  const items = handoffPayloadItems(draft);
  if (items.length === 0) return "无结构化条目";
  return items.map((item) => item.label).join("、");
}

export type ValidationStatusView =
  | "passed"
  | "passed_with_warnings"
  | "failed"
  | "indeterminate"
  | "unverified";

export interface ValidationView {
  status: ValidationStatusView | null;
  statusLabel: string;
  uncovered: boolean;
  covered: string[];
  limitations: string[];
  warnings: string[];
  violations: string[];
  indeterminate: string[];
  scopeText?: string;
  ruleSetVersion?: string;
  implementationVersion?: string;
  inputHash?: string;
}

const VALIDATION_STATUS_LABELS: Record<ValidationStatusView, string> = {
  passed: "核验通过",
  passed_with_warnings: "带警告通过",
  failed: "未通过",
  indeterminate: "无法判定",
  unverified: "未核验",
};

function validationStatus(value: unknown): ValidationStatusView | null {
  return value === "passed" || value === "passed_with_warnings" ||
    value === "failed" || value === "indeterminate" || value === "unverified"
    ? value
    : null;
}

function validationIssueMessages(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    if (typeof item === "string") return [item];
    const record = asRecord(item);
    if (!record) return [];
    const message = textOf(record.message);
    if (message) return [message];
    const code = textOf(record.code);
    const inputRef = textOf(record.input_ref);
    return code ? [inputRef ? `${code}（${inputRef}）` : code] : [];
  });
}

export function validationView(
  validation: unknown,
  fallbackStatus: ValidationStatusView | null = null,
): ValidationView | null {
  const report = asRecord(validation);
  const status = validationStatus(report?.status) ?? fallbackStatus;
  if (!report && status === null) return null;
  const scope = asRecord(report?.scope);
  const covered = Array.isArray(scope?.covered)
    ? scope.covered.filter((item): item is string => typeof item === "string")
    : [];
  const limitations = Array.isArray(scope?.limitations)
    ? scope.limitations.filter((item): item is string => typeof item === "string")
    : [];
  const uncovered = Boolean(scope && Array.isArray(scope.covered) && covered.length === 0);
  return {
    status,
    statusLabel: status ? VALIDATION_STATUS_LABELS[status] : "未核验",
    uncovered,
    covered,
    limitations,
    warnings: validationIssueMessages(report?.warnings),
    violations: validationIssueMessages(report?.violations),
    indeterminate: validationIssueMessages(report?.indeterminate),
    scopeText: validationScopeText(validation),
    ruleSetVersion: textOf(report?.rule_set_version) || undefined,
    implementationVersion: textOf(report?.implementation_version) || undefined,
    inputHash: textOf(report?.input_hash) || undefined,
  };
}

export function artifactValidationView(artifact: Artifact): ValidationView {
  const fallback: ValidationStatusView =
    artifact.validation_state === "verified"
      ? "passed"
      : artifact.validation_state === "failed"
        ? "failed"
        : artifact.validation_state === "indeterminate"
          ? "indeterminate"
          : "unverified";
  return validationView(artifact.validation_report, fallback) as ValidationView;
}

export function isExploratoryDraft(service: string, query: string, output: unknown): boolean {
  if (service === "sandbox-bash" || query === "Bash") return true;
  if (typeof output !== "object" || output === null) return false;
  const record = output as { kind?: unknown; exploratory?: unknown };
  return record.kind === "draft_smoke" || record.exploratory === true;
}

export function draftSmokeOutcomeLabel(output: unknown): string | undefined {
  if (typeof output !== "object" || output === null) return undefined;
  const record = output as {
    kind?: unknown;
    exploratory?: unknown;
    timed_out?: unknown;
    background?: unknown;
    exit_code?: unknown;
  };
  if (record.kind !== "draft_smoke" && record.exploratory !== true) return undefined;
  if (record.background === true) return "草稿后台试跑已启动，结果仅供探索参考";
  if (record.timed_out === true) return "草稿试跑已超时终止，结果仅供探索参考";
  if (typeof record.exit_code === "number" && record.exit_code !== 0) {
    return "草稿试跑非零退出，结果仅供探索参考";
  }
  return "草稿试跑已完成，结果仅供探索参考";
}

export function queryOutcomeLabel(output: unknown): string | undefined {
  const draftLabel = draftSmokeOutcomeLabel(output);
  if (draftLabel) return draftLabel;
  if (typeof output !== "object" || output === null) return undefined;
  const envelope = output as {
    ok?: boolean;
    validation?: { status?: string; scope?: { covered?: unknown } };
    error?: { code?: string; message?: string };
  };
  if (envelope.ok === false) {
    if (envelope.error?.code === "DOMAIN_VALIDATION_FAILED") return "领域服务返回成功，领域核验未通过";
    if (envelope.error?.code === "DOMAIN_INDETERMINATE") return "领域服务返回成功，无法判定";
    if (envelope.error?.code === "FORBIDDEN" || envelope.error?.code === "UNAUTHENTICATED") {
      return "权限拒绝";
    }
    if (envelope.error?.code === "INVALID_INPUT") return "输入格式错误";
    return "传输或服务失败";
  }
  const status = envelope.validation?.status;
  const validation = validationView(envelope.validation);
  let label = "领域服务返回成功，未核验";
  if (status === "passed") label = "领域服务返回成功，领域核验通过";
  else if (status === "passed_with_warnings") label = "领域服务返回成功，带警告通过";
  else if (status === "failed") label = "领域服务返回成功，领域核验未通过";
  else if (status === "indeterminate") label = "领域服务返回成功，无法判定";
  return validation?.uncovered ? `${label}，规则未覆盖` : label;
}

export function validationScopeText(validation: unknown): string | undefined {
  if (typeof validation !== "object" || validation === null) return undefined;
  const report = validation as {
    scope?: { covered?: unknown; limitations?: unknown };
    rule_set_version?: unknown;
    implementation_version?: unknown;
    input_hash?: unknown;
  };
  const covered = Array.isArray(report.scope?.covered)
    ? report.scope.covered.filter((item): item is string => typeof item === "string")
    : [];
  const limitations = Array.isArray(report.scope?.limitations)
    ? report.scope.limitations.filter((item): item is string => typeof item === "string")
    : [];
  const versions = [report.rule_set_version, report.implementation_version]
    .filter((item): item is string => typeof item === "string")
    .join("，");
  return [
    covered.length ? `适用范围：${covered.join("、")}` : "适用范围：无已编码覆盖，不能视为通过",
    ...limitations,
    versions ? `规则与实现版本：${versions}` : undefined,
    typeof report.input_hash === "string" ? `输入哈希：${report.input_hash}` : undefined,
  ].filter((item): item is string => Boolean(item)).join("\n");
}

export interface ArchiveDiagnostics {
  kind: "complete" | "object_incomplete" | "historical_limited" | "not_declared" | "incomplete";
  summary: string;
  details: string[];
}

export function archiveDiagnostics(status: RawArchiveStatus): ArchiveDiagnostics {
  const pendingCount = status.pending_count ?? 0;
  const limitedCount = status.limited_count ?? 0;
  const historicalLimited = status.historical_limited ?? limitedCount > 0;
  const objectIncomplete = status.object_incomplete ??
    (status.archive === "incomplete" && !historicalLimited);
  const details: string[] = [];
  if (pendingCount > 0) details.push(`待完成对象 ${pendingCount} 项`);
  if (status.anomaly_count > 0) details.push(`对象异常 ${status.anomaly_count} 项`);
  if (limitedCount > 0) details.push(`历史有限记录 ${limitedCount} 条：仅保留现存内容`);
  if (status.prompt_trimmed) details.push("上下文已裁剪，不代表原始事实丢失");
  if (status.archive === "not_declared" && status.record_count === 0) {
    return { kind: "not_declared", summary: "尚未声明原始档案", details };
  }
  if (objectIncomplete) {
    return {
      kind: "object_incomplete",
      summary: "对象不完整：部分原始记录缺失或尚未完成",
      details,
    };
  }
  if (historicalLimited) {
    return {
      kind: "historical_limited",
      summary: "历史记录有限：仅保留现存内容，与对象完整性无关",
      details,
    };
  }
  if (status.archive === "complete") {
    return {
      kind: "complete",
      summary: `原始档案完整（${status.record_count} 条）`,
      details,
    };
  }
  return {
    kind: "incomplete",
    summary: archiveStatusLabel(status).archive,
    details,
  };
}

export function archiveStatusLabel(status: RawArchiveStatus): {
  prompt: string;
  archive: string;
  tone: "complete" | "warning" | "neutral";
} {
  return {
    prompt: status.prompt_trimmed
      ? status.raw_missing
        ? "上下文已裁剪，但部分原始档案缺失"
        : "上下文已裁剪，完整原始记录仍保留"
      : "上下文未裁剪",
    archive: status.raw_missing
      ? "原始档案缺失或尚未完成"
      : `原始档案完整（${status.record_count} 条）`,
    tone: status.raw_missing ? "warning" : "complete",
  };
}
