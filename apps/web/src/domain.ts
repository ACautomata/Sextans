import { ApiError, type HandoffDocument, type LineageTreeNode, type Message, type RawArchiveStatus, type Session } from "@sextans/api-client";

export const RATE_LIMITED_MESSAGE = "操作过于频繁，请稍后再试";

export function rateLimitedMessage(retryAfter?: number | null): string {
  if (typeof retryAfter === "number" && Number.isFinite(retryAfter) && retryAfter > 0) {
    return `操作过于频繁，请 ${Math.ceil(retryAfter)} 秒后重试`;
  }
  return RATE_LIMITED_MESSAGE;
}

export function rateLimitedErrorMessage(error: unknown): string | null {
  if (error instanceof ApiError && (error.status === 429 || error.code === "RATE_LIMITED")) {
    return rateLimitedMessage(error.retryAfter);
  }
  return null;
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

export const STAGE_ORDER = ["molecule", "formulation", "material"] as const;

export const STAGE_LABELS: Record<string, string> = {
  molecule: "分子筛查",
  formulation: "配方筛查",
  material: "实验材料编写",
};

export const STAGE_COLORS: Record<string, string> = {
  molecule: "var(--blue)",
  formulation: "var(--blue-deep)",
  material: "var(--red)",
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
        detail: parts.join(" · "),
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

export function queryOutcomeLabel(output: unknown): string | undefined {
  if (typeof output !== "object" || output === null) return undefined;
  const envelope = output as {
    ok?: boolean;
    validation?: { status?: string };
    error?: { code?: string; message?: string };
  };
  if (envelope.ok === false) {
    if (envelope.error?.code === "DOMAIN_VALIDATION_FAILED") return "领域服务返回成功 · 领域核验未通过";
    if (envelope.error?.code === "DOMAIN_INDETERMINATE") return "领域服务返回成功 · 无法判定";
    if (envelope.error?.code === "FORBIDDEN" || envelope.error?.code === "UNAUTHENTICATED") {
      return "权限拒绝";
    }
    if (envelope.error?.code === "INVALID_INPUT") return "输入格式错误";
    return "传输或服务失败";
  }
  const status = envelope.validation?.status;
  if (status === "passed") return "领域服务返回成功 · 领域核验通过";
  if (status === "passed_with_warnings") return "领域服务返回成功 · 带警告通过";
  if (status === "failed") return "领域服务返回成功 · 领域核验未通过";
  if (status === "indeterminate") return "领域服务返回成功 · 无法判定";
  return "领域服务返回成功 · 未核验";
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
    .join(" · ");
  return [
    covered.length ? `适用范围：${covered.join("、")}` : "适用范围：无已编码覆盖，不能视为通过",
    ...limitations,
    versions ? `规则/实现版本：${versions}` : undefined,
    typeof report.input_hash === "string" ? `输入哈希：${report.input_hash}` : undefined,
  ].filter((item): item is string => Boolean(item)).join("\n");
}

export function archiveStatusLabel(status: RawArchiveStatus): {
  prompt: string;
  archive: string;
  tone: "complete" | "warning" | "neutral";
} {
  return {
    prompt: status.prompt_trimmed
      ? status.raw_missing
        ? "Prompt 已裁剪，但部分原始档案缺失"
        : "Prompt 已裁剪，完整原始记录仍保留"
      : "Prompt 未裁剪",
    archive: status.raw_missing
      ? "原始档案缺失或尚未完成"
      : `原始档案完整 · ${status.record_count} 条`,
    tone: status.raw_missing ? "warning" : "complete",
  };
}
