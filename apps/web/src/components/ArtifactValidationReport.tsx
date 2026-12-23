import type { Artifact } from "@sextans/api-client";
import { validationScopeText } from "../domain";

const STATE_LABELS = {
  verified: "已核验",
  failed: "未通过",
  indeterminate: "无法判定",
  unverified: "未核验",
} as const;

export function ArtifactValidationReport({ artifact }: { artifact: Artifact }) {
  const state = artifact.validation_state ?? "unverified";
  const report = artifact.validation_report;
  const scope = validationScopeText(report);
  return (
    <section className={`artifact-validation validation-${state}`}>
      <div className="artifact-note">
        领域核验：<strong>{STATE_LABELS[state]}</strong>
        {state === "failed" || state === "indeterminate" ? " · 探索记录，不是可确认的正式候选" : ""}
      </div>
      {scope && <p className="artifact-note" style={{ whiteSpace: "pre-wrap" }}>{scope}</p>}
      {report && (
        <details>
          <summary>查看完整原始核验报告</summary>
          <pre>{JSON.stringify(report, null, 2)}</pre>
        </details>
      )}
    </section>
  );
}
