import { describe, expect, it } from "vitest";
import { ApiError, type Message, type Session } from "@sextans/api-client";
import {
  actorLabel,
  apiErrorMessage,
  artifactFieldMessage,
  artifactKindLabel,
  fallbackErrorMessage,
  artifactStatusLabel,
  buildLineage,
  canHandoff,
  capabilityLabel,
  collectArtifactRefs,
  displayTitle,
  formatRatio,
  formulationRoleLabel,
  collectCapabilities,
  handoffTargetLabel,
  processParamLabel,
  queryLabel,
  reviewDecisionLabel,
  ruleCategoryLabel,
  ruleSeverityLabel,
  serviceLabel,
  sessionStatusLabel,
  stageLabel,
  queryOutcomeLabel,
} from "./domain";

function session(overrides: Partial<Session>): Session {
  return {
    id: "s1",
    tenant_id: "t1",
    user_id: "u1",
    kind: "legacy_stage",
    stage: "molecule",
    title: "会话",
    status: "active",
    depth: 0,
    parent_session_id: null,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    last_message_at: null,
    ...overrides,
  };
}

function message(overrides: Partial<Message>): Message {
  return {
    id: "m1",
    session_id: "s1",
    seq: 1,
    role: "assistant",
    content: [{ type: "text", text: "内容" }],
    artifact_refs: [],
    skill_activations: [],
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

describe("domain labels", () => {
  it("normalizes separator dots in display titles and names main actor", () => {
    expect(displayTitle("历史高镍三元电解液添加剂筛查 · 配方筛查")).toBe(
      "历史高镍三元电解液添加剂筛查：配方筛查",
    );
    expect(displayTitle("无分隔标题")).toBe("无分隔标题");
    expect(displayTitle("A · B · C")).toBe("A：B：C");
    expect(actorLabel("main")).toBe("主助手");
    expect(actorLabel("teammate:tm1")).toBe("teammate:tm1");
  });

  it("maps stages to Chinese business names", () => {
    expect(stageLabel("molecule")).toBe("分子筛查");
    expect(stageLabel("formulation")).toBe("配方筛查");
    expect(stageLabel("material")).toBe("实验材料编写");
    expect(stageLabel("unknown")).toBe("阶段");
  });

  it("maps formulation capabilities, roles, process params and rule categories", () => {
    expect(capabilityLabel("formulation_rules")).toBe("配方规则校验");
    expect(formulationRoleLabel("solvent")).toBe("溶剂");
    expect(formulationRoleLabel("lithium_salt")).toBe("锂盐");
    expect(formulationRoleLabel("unknown_role")).toBe("unknown_role");
    expect(processParamLabel("temperature_c")).toBe("温度（℃）");
    expect(processParamLabel("water_content_ppm")).toBe("水分（ppm）");
    expect(ruleCategoryLabel("compatibility")).toBe("相容性");
    expect(ruleCategoryLabel("safety")).toBe("安全");
    expect(ruleCategoryLabel("cost")).toBe("成本");
    expect(ruleCategoryLabel("regulatory")).toBe("法规");
    expect(ruleSeverityLabel("error")).toBe("硬约束");
    expect(ruleSeverityLabel("warning")).toBe("提示");
    expect(formatRatio(0.3)).toBe("30%");
    expect(formatRatio(0.045)).toBe("4.5%");
  });

  it("maps capabilities to Chinese business names and hides raw ids", () => {
    expect(capabilityLabel("molecule-screening")).toBe("分子筛查");
    expect(capabilityLabel("literature-evidence")).toBe("文献检索");
    expect(capabilityLabel("formulation-rules")).toBe("配方规则校验");
    expect(capabilityLabel("experiment-writing")).toBe("实验材料撰写");
    expect(capabilityLabel("experiment-templates")).toBe("实验模板");
    expect(capabilityLabel("some-raw-id")).toBe("领域能力");
  });

  it("maps services and queries to Chinese business names", () => {
    expect(serviceLabel("knowledge")).toBe("知识库");
    expect(serviceLabel("compound-library")).toBe("化合物库");
    expect(serviceLabel("compound")).toBe("化合物库");
    expect(serviceLabel("molecule-properties")).toBe("物性数据库");
    expect(serviceLabel("formulation-rules")).toBe("配方规则库");
    expect(serviceLabel("experiment-templates")).toBe("实验模板库");
    expect(serviceLabel("raw-service")).toBe("领域服务");
    expect(queryLabel("search_knowledge")).toBe("知识库检索");
    expect(queryLabel("search_compounds")).toBe("化合物检索");
    expect(queryLabel("raw_query")).toBe("领域查询");
  });

  it("maps statuses and review decisions", () => {
    expect(sessionStatusLabel("active")).toBe("进行中");
    expect(sessionStatusLabel("archived")).toBe("已归档");
    expect(artifactKindLabel("molecule_candidates")).toBe("候选分子");
    expect(artifactKindLabel("formulation_candidates")).toBe("候选配方");
    expect(artifactKindLabel("experiment_plan")).toBe("实验方案");
    expect(artifactStatusLabel("pending_review")).toBe("待确认");
    expect(artifactStatusLabel("approved")).toBe("已确认");
    expect(artifactStatusLabel("rejected")).toBe("已拒绝");
    expect(reviewDecisionLabel("allow")).toBe("放行");
    expect(reviewDecisionLabel("escalate")).toBe("需您确认");
    expect(reviewDecisionLabel("deny")).toBe("拒绝");
  });

  it("extracts field violations from artifact API errors for actionable messages", () => {
    const failure = new ApiError(400, "INVALID_INPUT", "ratio must be <= 1", null, {
      artifact_type: "experiment_plan",
      violations: [
        { path: "bill_of_materials[0].ratio", rule: "maximum", message: "ratio must be <= 1" },
      ],
    });
    expect(artifactFieldMessage(failure)).toBe(
      "bill_of_materials[0].ratio：ratio must be <= 1",
    );
    expect(artifactFieldMessage(new ApiError(400, "INVALID_INPUT", "ratio must be <= 1"))).toBeNull();
    expect(artifactFieldMessage(new Error("boom"))).toBeNull();
  });

  it("localizes rate limit errors to Chinese with an optional retry hint", () => {
    expect(apiErrorMessage(new ApiError(429, "RATE_LIMITED", "too many requests"), "发送失败")).toBe(
      "操作过于频繁，请稍后再试",
    );
    expect(
      apiErrorMessage(new ApiError(429, "RATE_LIMITED", "too many requests", 12), "发送失败"),
    ).toBe("操作过于频繁，请 12 秒后重试");
    expect(apiErrorMessage(new ApiError(503, "RATE_LIMITED", "busy"), "发送失败")).toBe(
      "操作过于频繁，请稍后再试",
    );
    expect(apiErrorMessage(new ApiError(500, "INTERNAL", "internal server error"), "发送失败")).toBe(
      "internal server error",
    );
    expect(apiErrorMessage(new Error("boom"), "发送失败")).toBe("发送失败");
    expect(fallbackErrorMessage(new ApiError(429, "RATE_LIMITED", "too many requests"), "停止失败")).toBe(
      "操作过于频繁，请稍后再试",
    );
    expect(fallbackErrorMessage(new ApiError(502, "UPSTREAM_UNAVAILABLE", "down"), "停止失败")).toBe(
      "停止失败",
    );
  });

  it.each([
    ["RATE_LIMITED", "account temporarily locked", "登录失败次数过多，账号已暂时锁定，请稍后再试"],
    ["RATE_LIMITED", "too many concurrent runs", "系统繁忙，运行容量已满，请稍后查看任务状态"],
    ["INTERNAL", "teammate capacity reached", "系统繁忙，运行容量已满，请稍后查看任务状态"],
    ["INTERNAL", "Too Many Requests", "操作过于频繁，请稍后再试"],
    ["", "proxy error", "暂时无法处理请求，请稍后再试"],
    ["UNKNOWN", "服务暂不可用，请联系管理员", "服务暂不可用，请联系管理员"],
    ["RUNTIME_CAPACITY_EXCEEDED", "too many requests", "系统繁忙，运行容量已满，请稍后查看任务状态"],
  ])("retains meaningful 429 feedback from %s / %s", (code, message, expected) => {
    const failure = new ApiError(429, code, message);
    expect(apiErrorMessage(failure, "发送失败")).toBe(expected);
    expect(fallbackErrorMessage(failure, "停止失败")).toBe(expected);
  });
});

describe("handoff rules", () => {
  it("does not allow new handoffs from research tasks or historical stage sessions", () => {
    expect(canHandoff(session({ kind: "research_task", stage: null }))).toBe(false);
    expect(canHandoff(session({ kind: "legacy_stage", stage: "molecule", depth: 0 }))).toBe(false);
    expect(canHandoff(session({ kind: "legacy_stage", stage: "formulation", depth: 1 }))).toBe(false);
    expect(canHandoff(session({ kind: "legacy_stage", stage: "material", depth: 2 }))).toBe(false);
    expect(canHandoff(session({ kind: "research_task", stage: null, status: "archived" }))).toBe(false);
  });

  it("names the original next stage for historical handoff presentation only", () => {
    expect(handoffTargetLabel(session({ kind: "research_task", stage: null }))).toBeNull();
    expect(handoffTargetLabel(session({ kind: "legacy_stage", stage: "molecule" }))).toBe("配方筛查");
    expect(handoffTargetLabel(session({ kind: "legacy_stage", stage: "formulation" }))).toBe("实验材料编写");
    expect(handoffTargetLabel(session({ kind: "legacy_stage", stage: "material" }))).toBeNull();
  });
});

describe("lineage and context data", () => {
  it("builds a tree from flat sessions including forks", () => {
    const root = session({ id: "s1" });
    const childA = session({ id: "s2", parent_session_id: "s1", stage: "formulation", depth: 1 });
    const childB = session({
      id: "s3",
      parent_session_id: "s1",
      stage: "formulation",
      depth: 1,
      status: "archived",
    });
    const grandchild = session({ id: "s4", parent_session_id: "s2", stage: "material", depth: 2 });
    const tree = buildLineage([grandchild, childB, root, childA]);
    expect(tree).toHaveLength(1);
    expect(tree[0].session.id).toBe("s1");
    expect(tree[0].children.map((n) => n.session.id)).toEqual(["s2", "s3"]);
    expect(tree[0].children[0].children.map((n) => n.session.id)).toEqual(["s4"]);
  });

  it("treats sessions whose parent is missing as roots", () => {
    const orphan = session({ id: "s9", parent_session_id: "missing", depth: 1 });
    const tree = buildLineage([orphan]);
    expect(tree.map((n) => n.session.id)).toEqual(["s9"]);
  });

  it("collects enabled capabilities and artifact refs from messages", () => {
    const messages = [
      message({ id: "m1", skill_activations: ["molecule-screening", { skill_id: "literature-evidence" }] }),
      message({ id: "m2", skill_activations: [{ skill: "molecule-screening" }], artifact_refs: ["art-1"] }),
      message({ id: "m3", artifact_refs: ["art-1", "art-2"] }),
    ];
    expect(collectCapabilities(messages)).toEqual(["molecule-screening", "literature-evidence"]);
    expect(collectArtifactRefs(messages)).toEqual(["art-1", "art-2"]);
  });
});

describe("deterministic domain validation states", () => {
  it("keeps transport success, validation outcome and human confirmation distinct", () => {
    expect(queryOutcomeLabel({ ok: true, validation: { status: "passed" } })).toBe("领域服务返回成功，领域核验通过");
    expect(queryOutcomeLabel({ ok: true, validation: { status: "passed_with_warnings" } })).toBe("领域服务返回成功，带警告通过");
    expect(queryOutcomeLabel({ ok: true, validation: { status: "failed" } })).toBe("领域服务返回成功，领域核验未通过");
    expect(queryOutcomeLabel({ ok: true, validation: { status: "indeterminate" } })).toBe("领域服务返回成功，无法判定");
    expect(queryOutcomeLabel({ ok: false, error: { code: "FORBIDDEN" } })).toBe("权限拒绝");
    expect(queryOutcomeLabel({ ok: true, validation: { status: "unverified" } })).toBe("领域服务返回成功，未核验");
    expect(queryOutcomeLabel({ ok: false, error: { code: "DOMAIN_VALIDATION_FAILED" } })).toBe("领域服务返回成功，领域核验未通过");
    expect(queryOutcomeLabel({ ok: false, error: { code: "DOMAIN_INDETERMINATE" } })).toBe("领域服务返回成功，无法判定");
  });
});
