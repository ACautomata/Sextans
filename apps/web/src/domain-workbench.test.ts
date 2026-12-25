import { describe, expect, it } from "vitest";
import type { RawArchiveStatus, Session, User } from "@sextans/api-client";
import {
  archiveDiagnostics,
  canCreateSession,
  queryOutcomeLabel,
  sessionWriteAccess,
  userRoleLabel,
  validationView,
} from "./domain";

function user(overrides: Partial<User> = {}): User {
  return { id: "u1", tenant_id: "t1", username: "u1", display_name: "用户", role: "member", ...overrides };
}

function session(overrides: Partial<Session> = {}): Session {
  return {
    id: "s1", tenant_id: "t1", user_id: "u1", kind: "research_task", stage: null,
    title: "研发任务", status: "active", depth: 0, parent_session_id: null,
    created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", last_message_at: null,
    ...overrides,
  };
}

describe("session and role write access", () => {
  it("allows only active owners with member or admin roles to write", () => {
    expect(sessionWriteAccess(session(), user()).canWrite).toBe(true);
    expect(sessionWriteAccess(session(), user({ role: "admin" })).canWrite).toBe(true);
    const viewer = sessionWriteAccess(session(), user({ role: "viewer" }));
    expect(viewer.canWrite).toBe(false);
    expect(viewer.reason).toBe("viewer");
    const adminOther = sessionWriteAccess(session({ user_id: "u2" }), user({ role: "admin" }));
    expect(adminOther.canWrite).toBe(false);
    expect(adminOther.reason).toBe("not_owner");
    expect(sessionWriteAccess(session({ kind: "legacy_stage", stage: "molecule" }), user()).reason)
      .toBe("legacy_stage");
    expect(sessionWriteAccess(session({ read_only: true }), user()).reason).toBe("read_only");
    expect(sessionWriteAccess(session({ status: "initializing" }), user()).reason).toBe("not_active");
  });

  it("hides task creation for viewers and names roles in Chinese", () => {
    expect(canCreateSession(user({ role: "member" }))).toBe(true);
    expect(canCreateSession(user({ role: "admin" }))).toBe(true);
    expect(canCreateSession(user({ role: "viewer" }))).toBe(false);
    expect(userRoleLabel("admin")).toBe("管理员");
    expect(userRoleLabel("member")).toBe("成员");
    expect(userRoleLabel("viewer")).toBe("查看者");
  });
});

describe("archive diagnostics", () => {
  const base: RawArchiveStatus = {
    record_count: 3, archive: "incomplete", prompt_trimmed: false, raw_missing: true,
    last_sequence: 3, anomaly_count: 0,
  };

  it("distinguishes historical limited content from object incompleteness", () => {
    const limited = archiveDiagnostics({
      ...base, historical_limited: true, limited_count: 3, object_incomplete: false,
      pending_count: 0, anomaly_count: 0,
    });
    expect(limited.kind).toBe("historical_limited");
    expect(limited.summary).toContain("历史记录有限");
    expect(limited.summary).not.toContain("对象不完整");
    expect(limited.details.join(" ")).toContain("历史有限记录 3 条");

    const pending = archiveDiagnostics({
      ...base, historical_limited: false, limited_count: 0, object_incomplete: true,
      pending_count: 2, anomaly_count: 1,
    });
    expect(pending.kind).toBe("object_incomplete");
    expect(pending.summary).toContain("对象不完整");
    expect(pending.details.join(" ")).toContain("待完成对象 2 项");
    expect(pending.details.join(" ")).toContain("对象异常 1 项");
  });

  it("treats not_declared and prompt trimming without claiming raw loss", () => {
    const notDeclared = archiveDiagnostics({
      ...base, archive: "not_declared", record_count: 0, prompt_trimmed: false, raw_missing: true,
    });
    expect(notDeclared.kind).toBe("not_declared");
    expect(notDeclared.summary).toBe("尚未声明原始档案");

    const trimmed = archiveDiagnostics({
      ...base, archive: "complete", raw_missing: false, prompt_trimmed: true,
      historical_limited: false, object_incomplete: false,
    });
    expect(trimmed.kind).toBe("complete");
    expect(trimmed.details.join(" ")).toContain("上下文已裁剪");
    expect(trimmed.details.join(" ")).toContain("不代表原始事实丢失");
  });
});

describe("validation presentation", () => {
  const scope = { domain: "molecule", covered: ["ranking"], limitations: ["仅当前规则"], required_inputs: [] };

  it("separates MCP success, pass, warning pass, failure, indeterminate and uncovered rules", () => {
    const passed = validationView({ status: "passed", scope });
    expect(passed?.statusLabel).toBe("核验通过");
    expect(passed?.uncovered).toBe(false);
    const warned = validationView({
      status: "passed_with_warnings", scope,
      warnings: [{ code: "conflict", message: "自报物性与计算值冲突" }],
    });
    expect(warned?.statusLabel).toBe("带警告通过");
    expect(warned?.warnings).toEqual(["自报物性与计算值冲突"]);
    expect(validationView({ status: "failed", scope, violations: [{ message: "比例超出" }] })?.statusLabel)
      .toBe("未通过");
    expect(validationView({ status: "indeterminate", scope })?.statusLabel).toBe("无法判定");
    expect(validationView({ status: "unverified", scope })?.statusLabel).toBe("未核验");

    const uncovered = validationView({ status: "passed", scope: { ...scope, covered: [] } });
    expect(uncovered?.uncovered).toBe(true);
    expect(uncovered?.statusLabel).toBe("核验通过");
  });

  it("never presents a pass over uncovered rules as fully validated", () => {
    expect(queryOutcomeLabel({
      ok: true, validation: { status: "passed", scope: { ...scope, covered: [] } },
    })).toBe("领域服务返回成功 · 领域核验通过 · 规则未覆盖");
    expect(queryOutcomeLabel({
      ok: true, validation: { status: "passed", scope },
    })).toBe("领域服务返回成功 · 领域核验通过");
  });
});
