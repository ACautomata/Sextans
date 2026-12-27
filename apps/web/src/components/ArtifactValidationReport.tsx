import type { Artifact } from "@sextans/api-client";
import { artifactValidationView } from "../domain";
import { useDetailReplacement } from "./DetailReplacement";

export function ArtifactValidationReport({ artifact }: { artifact: Artifact }) {
  const { validationReplaced } = useDetailReplacement();
  const state = artifact.validation_state ?? "unverified";
  const report = artifact.validation_report;
  const view = artifactValidationView(artifact);
  const issues = [
    ...view.violations.map((message) => ({ kind: "未通过", message })),
    ...view.indeterminate.map((message) => ({ kind: "无法判定", message })),
    ...view.warnings.map((message) => ({ kind: "提示", message })),
  ];
  const passed = view.status === "passed" || view.status === "passed_with_warnings";
  return (
    <section className={`artifact-validation validation-${state}`}>
      <div className="artifact-note">
        领域核验：<strong>{view.statusLabel}</strong>
        {(state === "failed" || state === "indeterminate") && (
          <span className="ctx-inline">探索记录，不能确认为正式候选</span>
        )}
      </div>
      {view.uncovered && (
        <p className="artifact-note artifact-uncovered" role="status">
          规则未覆盖，不能视为通过
        </p>
      )}
      {passed && (
        <p className="artifact-note">
          仅覆盖当前已编码规则：{view.covered.join("、") || "无"}
        </p>
      )}
      {!validationReplaced && issues.length > 0 && (
        <ul className="artifact-validation-issues">
          {issues.map((issue, index) => (
            <li key={`${issue.kind}-${index}`}>{issue.kind}：{issue.message}</li>
          ))}
        </ul>
      )}
      {!validationReplaced && view.scopeText && (
        <p className="artifact-note" style={{ whiteSpace: "pre-wrap" }}>{view.scopeText}</p>
      )}
      {!validationReplaced && report && (
        <details>
          <summary>查看完整原始核验报告</summary>
          <pre>{JSON.stringify(report, null, 2)}</pre>
        </details>
      )}
    </section>
  );
}
