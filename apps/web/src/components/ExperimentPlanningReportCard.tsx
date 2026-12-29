import type { Artifact, ExportFormat } from "@sextans/api-client";
import { artifactValidationView, processParamLabel } from "../domain";
import type { ArtifactGeneratedDisplay } from "../generative-ui/artifact-binding";
import { ArtifactCardShell } from "./ArtifactCardShell";
import { ArtifactDisplayBody } from "./ArtifactDisplayBody";
import { ArtifactRevision } from "./ArtifactRevision";
import type { ArtifactDecideHandler } from "./useArtifactEdit";

interface MetricEntry {
  name?: string;
  metric_key?: string;
  value?: number;
  unit?: string;
}

interface ConstraintEntry {
  name?: string;
  metric_key?: string;
  target?: number;
  tolerance?: number;
}

interface SectionEntry {
  key?: string;
  title?: string;
  content?: string;
}

interface RunRefEntry {
  tool_call_id?: string;
  run_id?: string;
  purpose?: string;
}

interface MetricRow {
  key: string;
  name: string;
  valueText: string;
  unit: string;
  targetText: string;
  toleranceText: string;
}

function recordsOf<T>(value: unknown): T[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is T => Boolean(item) && typeof item === "object");
}

function textOf(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function finiteOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function numberText(value: unknown): string {
  const finite = finiteOrNull(value);
  return finite === null ? "—" : String(finite);
}

function metricRowsOf(payload: Record<string, unknown>): MetricRow[] {
  const metrics = recordsOf<MetricEntry>(payload.quoted_metrics);
  const constraints = recordsOf<ConstraintEntry>(payload.objective_constraints);
  const usedConstraint = new Set<number>();
  const rows: MetricRow[] = metrics.map((metric, index) => {
    const metricKey = textOf(metric.metric_key);
    const constraintIndex = constraints.findIndex(
      (c, i) => !usedConstraint.has(i) && textOf(c.metric_key) === metricKey,
    );
    const constraint = constraintIndex >= 0 ? constraints[constraintIndex] : undefined;
    if (constraintIndex >= 0) usedConstraint.add(constraintIndex);
    return {
      key: `${metricKey || textOf(metric.name) || "metric"}-${index}`,
      name: textOf(metric.name) || "引用指标",
      valueText: numberText(metric.value),
      unit: textOf(metric.unit) || "—",
      targetText: numberText(constraint?.target),
      toleranceText: numberText(constraint?.tolerance),
    };
  });
  constraints.forEach((constraint, index) => {
    if (usedConstraint.has(index)) return;
    rows.push({
      key: `constraint-${textOf(constraint.metric_key)}-${index}`,
      name: textOf(constraint.name) || "目标约束",
      valueText: "—",
      unit: "—",
      targetText: numberText(constraint.target),
      toleranceText: numberText(constraint.tolerance),
    });
  });
  return rows;
}

export function ExperimentPlanningReportCard({
  artifact,
  onDecide,
  onExport,
  busy = false,
  exporting = null,
  exportError = null,
  readOnly = false,
  generated = null,
}: {
  artifact: Artifact;
  onDecide?: ArtifactDecideHandler;
  onExport?: (format: ExportFormat) => void;
  busy?: boolean;
  exporting?: ExportFormat | null;
  exportError?: string | null;
  readOnly?: boolean;
  generated?: ArtifactGeneratedDisplay | null;
}) {
  const payload = artifact.payload;
  const goal = textOf(payload.goal);
  const modelRationale = textOf(payload.model_rationale);
  const parameters =
    payload.parameters && typeof payload.parameters === "object" && !Array.isArray(payload.parameters)
      ? Object.entries(payload.parameters as Record<string, unknown>)
      : [];
  const metricRows = metricRowsOf(payload);
  const sections = recordsOf<SectionEntry>(payload.sections);
  const runRefs = recordsOf<RunRefEntry>(payload.run_refs);
  const view = artifactValidationView(artifact);
  const exportingAny = exporting !== null;

  const validation = (
    <section className="artifact-validation validation-verified">
      <h3 className="section-label">核验结论与警告</h3>
      <p className="artifact-note">
        确定性核验结论：<strong>{view?.statusLabel ?? "未核验"}</strong>
      </p>
      {view && view.warnings.length > 0 && (
        <ul className="artifact-validation-issues">
          {view.warnings.map((message, index) => (
            <li key={`warning-${index}`}>警告：{message}</li>
          ))}
        </ul>
      )}
      {view && view.violations.length > 0 && (
        <ul className="artifact-validation-issues">
          {view.violations.map((message, index) => (
            <li key={`violation-${index}`}>未通过项：{message}</li>
          ))}
        </ul>
      )}
      {view && view.limitations.length > 0 && (
        <ul className="artifact-validation-issues">
          {view.limitations.map((text, index) => (
            <li key={`limitation-${index}`}>适用范围说明：{text}</li>
          ))}
        </ul>
      )}
    </section>
  );

  const nativeBody = () => (
    <>
      {artifact.summary && <p className="artifact-summary">{artifact.summary}</p>}

      <h3 className="section-label">目标</h3>
      <p className="plan-objective">{goal || "—"}</p>

      <h3 className="section-label">模型依据</h3>
      <p className="plan-objective">{modelRationale || "—"}</p>

      <h3 className="section-label">参数表</h3>
      {parameters.length === 0 ? (
        <p className="ctx-empty">暂无参数</p>
      ) : (
        <table className="result-table">
          <thead>
            <tr>
              <th>参数</th>
              <th>数值</th>
            </tr>
          </thead>
          <tbody>
            {parameters.map(([key, value]) => (
              <tr key={key}>
                <td>{processParamLabel(key)}</td>
                <td>{numberText(value)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <h3 className="section-label">指标与目标约束</h3>
      {metricRows.length === 0 ? (
        <p className="ctx-empty">暂无引用指标</p>
      ) : (
        <table className="result-table">
          <thead>
            <tr>
              <th>指标</th>
              <th>数值</th>
              <th>单位</th>
              <th>目标值</th>
              <th>容差</th>
            </tr>
          </thead>
          <tbody>
            {metricRows.map((row) => (
              <tr key={row.key}>
                <td>{row.name}</td>
                <td>{row.valueText}</td>
                <td>{row.unit}</td>
                <td>{row.targetText}</td>
                <td>{row.toleranceText}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <h3 className="section-label">规划章节</h3>
      {sections.length === 0 ? (
        <p className="ctx-empty">暂无章节</p>
      ) : (
        <div className="plan-sections">
          {sections.map((section, index) => (
            <section className="plan-section" key={textOf(section.key) || index}>
              <h4 className="plan-section-title">{textOf(section.title) || "章节"}</h4>
              {textOf(section.content)
                .split("\n")
                .map((line, lineIndex) => (
                  <p className="plan-section-line" key={lineIndex}>
                    {line}
                  </p>
                ))}
            </section>
          ))}
        </div>
      )}

      <details className="report-sources">
        <summary>来源证据</summary>
        {runRefs.length === 0 ? (
          <p className="ctx-empty">暂无来源记录</p>
        ) : (
          <ul className="plan-evidence">
            {runRefs.map((ref, index) => (
              <li key={`${index}`}>
                来源 {index + 1}：{textOf(ref.purpose) || "当前会话正式求解记录"}
              </li>
            ))}
          </ul>
        )}
      </details>
    </>
  );

  return (
    <ArtifactCardShell
      kind={artifact.artifact_type}
      title={artifact.title}
      status={artifact.status}
      busy={busy}
      readOnly={readOnly}
      editable={false}
      revision={<ArtifactRevision artifact={artifact} />}
      validation={validation}
      footer={
        <>
          {!readOnly && onExport && (
            <div className="artifact-actions artifact-export-actions">
              <button
                type="button"
                className="btn btn-sm"
                disabled={busy || exportingAny}
                onClick={() => onExport("docx")}
              >
                {exporting === "docx" ? "正在导出…" : "导出 Word"}
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={busy || exportingAny}
                onClick={() => onExport("pdf")}
              >
                {exporting === "pdf" ? "正在导出…" : "导出 PDF"}
              </button>
            </div>
          )}
          {exportError && (
            <div className="artifact-note danger" role="alert">
              {exportError}
            </div>
          )}
        </>
      }
      onConfirm={() => onDecide?.("confirm", undefined)}
      onReject={() => onDecide?.("reject", undefined)}
    >
      <ArtifactDisplayBody display={generated} editing={false} renderNative={nativeBody} />
    </ArtifactCardShell>
  );
}
