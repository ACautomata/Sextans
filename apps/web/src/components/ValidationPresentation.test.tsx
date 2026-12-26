import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { Artifact } from "@sextans/api-client";
import type { ReviewRecord } from "../stream";
import { ArtifactValidationReport } from "./ArtifactValidationReport";
import { QueryRecordCard } from "./QueryRecordCard";

const scope = { domain: "formulation", covered: ["ratio.sum"], limitations: ["仅当前编码规则"] };

function review(output: unknown): ReviewRecord {
  return {
    toolCallId: "call-1", toolName: "validate_formulation", mcpServer: "formulation",
    input: { formulation: {} }, decision: "allow", reason: "常规校验", rule: "classifier",
    reviewMode: "auto", status: "success", output, durationMs: 12,
  };
}

function artifact(overrides: Partial<Artifact>): Artifact {
  return {
    id: "art-1", tenant_id: "t1", session_id: "s1", artifact_type: "formulation_candidates",
    title: "候选配方", summary: "摘要", payload: {}, status: "pending_review",
    created_at: "2026-01-01T00:00:00Z", ...overrides,
  };
}

describe("query validation presentation", () => {
  it("shows call success, warning pass and warning details separately", () => {
    render(
      <QueryRecordCard review={review({
        ok: true,
        validation: {
          status: "passed_with_warnings", scope,
          warnings: [{ code: "conflict", message: "自报物性与计算值冲突" }],
        },
      })} />,
    );
    expect(screen.getByText("领域服务调用成功")).toBeInTheDocument();
    expect(screen.getByText("领域服务返回成功 · 带警告通过")).toBeInTheDocument();
    expect(screen.getAllByText(/自报物性与计算值冲突/).length).toBeGreaterThan(0);
    expect(screen.getByText(/仅当前编码规则/)).toBeInTheDocument();
    expect(screen.queryByText("领域服务返回成功 · 领域核验未通过")).not.toBeInTheDocument();
  });

  it("shows failure, indeterminate and uncovered rules as separate outcomes", () => {
    const { rerender } = render(
      <QueryRecordCard review={review({
        ok: true,
        validation: { status: "failed", scope, violations: [{ message: "N/P 比例超过 1" }] },
      })} />,
    );
    expect(screen.getByText("领域服务返回成功 · 领域核验未通过")).toBeInTheDocument();
    expect(screen.getAllByText(/N\/P 比例超过 1/).length).toBeGreaterThan(0);

    rerender(
      <QueryRecordCard review={review({
        ok: true,
        validation: { status: "indeterminate", scope, indeterminate: [{ message: "缺少 CAS 号" }] },
      })} />,
    );
    expect(screen.getByText("领域服务返回成功 · 无法判定")).toBeInTheDocument();
    expect(screen.getAllByText(/缺少 CAS 号/).length).toBeGreaterThan(0);

    rerender(
      <QueryRecordCard review={review({
        ok: true,
        validation: { status: "passed", scope: { ...scope, covered: [] } },
      })} />,
    );
    expect(screen.getByText("领域服务返回成功 · 领域核验通过 · 规则未覆盖")).toBeInTheDocument();
    expect(screen.getByText("规则未覆盖：无已编码覆盖，不能视为通过")).toBeInTheDocument();
  });

  it("shows failed domain calls without claiming call success", () => {
    render(
      <QueryRecordCard review={review({
        ok: false, error: { code: "DOMAIN_VALIDATION_FAILED", message: "核验未通过" },
      })} />,
    );
    expect(screen.getByText("领域服务调用未成功")).toBeInTheDocument();
    expect(screen.getByText("领域服务返回成功 · 领域核验未通过")).toBeInTheDocument();
  });
});

describe("artifact validation presentation", () => {
  it("distinguishes passed, warning pass, failed, indeterminate and unverified", () => {
    const { rerender } = render(
      <ArtifactValidationReport artifact={artifact({
        validation_state: "verified",
        validation_report: { status: "passed", scope, findings: [] },
      })} />,
    );
    expect(screen.getByText("核验通过")).toBeInTheDocument();
    expect(screen.getByText(/适用范围：ratio.sum/)).toBeInTheDocument();

    rerender(
      <ArtifactValidationReport artifact={artifact({
        validation_state: "verified",
        validation_report: {
          status: "passed_with_warnings", scope,
          warnings: [{ code: "w1", message: "提示：比例接近上限" }],
        },
      })} />,
    );
    expect(screen.getByText("带警告通过")).toBeInTheDocument();
    expect(screen.getAllByText(/提示：比例接近上限/).length).toBeGreaterThan(0);

    rerender(
      <ArtifactValidationReport artifact={artifact({
        validation_state: "failed",
        validation_report: {
          status: "failed", scope,
          violations: [{ code: "v1", message: "比例超出上限" }],
        },
      })} />,
    );
    expect(screen.getByText("未通过")).toBeInTheDocument();
    expect(screen.getAllByText(/比例超出上限/).length).toBeGreaterThan(0);
    expect(screen.getByText(/探索记录，不是可确认的正式候选/)).toBeInTheDocument();

    rerender(
      <ArtifactValidationReport artifact={artifact({
        validation_state: "indeterminate",
        validation_report: { status: "indeterminate", scope, indeterminate: [{ message: "规则版本未知" }] },
      })} />,
    );
    expect(screen.getByText("无法判定")).toBeInTheDocument();
    expect(screen.getAllByText(/规则版本未知/).length).toBeGreaterThan(0);

    rerender(<ArtifactValidationReport artifact={artifact({ validation_state: "unverified" })} />);
    expect(screen.getByText("未核验")).toBeInTheDocument();
  });

  it("labels uncovered rules and says the pass only applies to current encoded rules", () => {
    render(
      <ArtifactValidationReport artifact={artifact({
        validation_state: "verified",
        validation_report: { status: "passed", scope: { ...scope, covered: [] } },
      })} />,
    );
    expect(screen.getByText("规则未覆盖：无已编码覆盖，不能视为通过")).toBeInTheDocument();
    expect(screen.getByText(/核验通过仅适用于当前已编码规则/)).toBeInTheDocument();
  });
});
