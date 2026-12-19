import { useState } from "react";
import type { Artifact, ArtifactAction } from "@sextans/api-client";
import {
  artifactKindLabel,
  artifactStatusLabel,
  formatRatio,
  formulationRoleLabel,
  processParamLabel,
  ruleCategoryLabel,
  ruleSeverityLabel,
} from "../domain";

export interface FormulationComponentEntry {
  name?: string;
  role?: string;
  ratio?: number;
}

export interface ValidationFindingEntry {
  rule_key?: string;
  description?: string;
  category?: string;
  severity?: string;
  passed?: boolean;
  message?: string;
}

export interface ValidationReportEntry {
  passed?: boolean;
  rules_checked?: number;
  errors?: number;
  warnings?: number;
  findings?: ValidationFindingEntry[];
}

export interface FormulationCandidateEntry {
  name?: string;
  components?: FormulationComponentEntry[];
  process_params?: Record<string, unknown>;
  validation_report?: ValidationReportEntry;
  rationale?: string;
}

interface ProcessParamDraft {
  key: string;
  value: string;
}

interface CandidateDraft {
  name: string;
  ratios: string[];
  params: ProcessParamDraft[];
}

function candidatesOf(artifact: Artifact): FormulationCandidateEntry[] {
  const raw = artifact.payload.candidates;
  if (!Array.isArray(raw)) return [];
  return raw.filter(
    (item): item is FormulationCandidateEntry => Boolean(item) && typeof item === "object",
  );
}

function componentsOf(candidate: FormulationCandidateEntry): FormulationComponentEntry[] {
  return Array.isArray(candidate.components) ? candidate.components : [];
}

function paramsOf(candidate: FormulationCandidateEntry): ProcessParamDraft[] {
  const params = candidate.process_params;
  if (!params || typeof params !== "object") return [];
  return Object.entries(params).map(([key, value]) => ({
    key,
    value: value === null || value === undefined ? "" : String(value),
  }));
}

function formatParamValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  return String(value);
}

function parseParamValue(raw: string): unknown {
  const trimmed = raw.trim();
  if (trimmed === "") return "";
  const numeric = Number(trimmed);
  return Number.isFinite(numeric) ? numeric : trimmed;
}

function ratioText(ratio: unknown): string {
  return typeof ratio === "number" && Number.isFinite(ratio) ? String(ratio) : "";
}

function validateDrafts(drafts: CandidateDraft[]): string | null {
  for (const draft of drafts) {
    for (const raw of draft.ratios) {
      const value = Number(raw.trim());
      if (raw.trim() === "" || !Number.isFinite(value) || value < 0 || value > 1) {
        return "配比必须在 0 到 1 之间";
      }
    }
  }
  return null;
}

function reportSummary(report: ValidationReportEntry | undefined): string {
  if (!report) return "暂无规则校验报告";
  const checked = typeof report.rules_checked === "number" ? report.rules_checked : 0;
  const errors = typeof report.errors === "number" ? report.errors : 0;
  const warnings = typeof report.warnings === "number" ? report.warnings : 0;
  if (report.passed === false || errors > 0) {
    return `未通过 · ${errors} 条硬约束未满足`;
  }
  const base = `通过 · 共校验 ${checked} 条规则`;
  return warnings > 0 ? `${base}，含 ${warnings} 条提示` : base;
}

function findingStatus(finding: ValidationFindingEntry): string {
  if (finding.passed) return "通过";
  return finding.severity === "warning" ? "需关注" : "未通过";
}

export function FormulationCandidatesCard({
  artifact,
  onDecide,
  busy = false,
  readOnly = false,
}: {
  artifact: Artifact;
  onDecide?: (
    action: ArtifactAction,
    payload?: Record<string, unknown>,
  ) => void | Promise<boolean>;
  busy?: boolean;
  readOnly?: boolean;
}) {
  const candidates = candidatesOf(artifact);
  const [editing, setEditing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [editError, setEditError] = useState<string | null>(null);
  const [drafts, setDrafts] = useState<CandidateDraft[]>([]);
  const pending = artifact.status === "pending_review" && !readOnly;

  function startEditing() {
    setEditError(null);
    setDrafts(
      candidates.map((candidate) => ({
        name: candidate.name ?? "",
        ratios: componentsOf(candidate).map((component) => ratioText(component.ratio ?? 0)),
        params: paramsOf(candidate),
      })),
    );
    setEditing(true);
  }

  function updateName(index: number, value: string) {
    setDrafts((current) =>
      current.map((draft, i) => (i === index ? { ...draft, name: value } : draft)),
    );
  }

  function updateRatio(candidateIndex: number, componentIndex: number, value: string) {
    setDrafts((current) =>
      current.map((draft, i) =>
        i === candidateIndex
          ? {
              ...draft,
              ratios: draft.ratios.map((item, j) => (j === componentIndex ? value : item)),
            }
          : draft,
      ),
    );
  }

  function updateParam(candidateIndex: number, paramIndex: number, value: string) {
    setDrafts((current) =>
      current.map((draft, i) =>
        i === candidateIndex
          ? {
              ...draft,
              params: draft.params.map((param, j) =>
                j === paramIndex ? { ...param, value } : param,
              ),
            }
          : draft,
      ),
    );
  }

  async function saveEdit() {
    const problem = validateDrafts(drafts);
    if (problem) {
      setEditError(problem);
      return;
    }
    const updated = candidates.map((candidate, index) => {
      const draft = drafts[index];
      const components = componentsOf(candidate).map((component, componentIndex) => ({
        ...component,
        ratio: Number(draft?.ratios[componentIndex] ?? component.ratio ?? 0),
      }));
      const process_params: Record<string, unknown> = {};
      for (const param of draft?.params ?? []) {
        process_params[param.key] = parseParamValue(param.value);
      }
      return {
        ...candidate,
        name: draft?.name ?? candidate.name ?? "",
        components,
        process_params,
      };
    });
    setEditError(null);
    setSaving(true);
    try {
      const result = await onDecide?.("edit", { ...artifact.payload, candidates: updated });
      if (result === false) {
        setEditError("保存失败，修改已保留，请重试");
        return;
      }
      setEditing(false);
    } catch {
      setEditError("保存失败，修改已保留，请重试");
    } finally {
      setSaving(false);
    }
  }

  return (
    <article className="msg msg-artifact">
      <div className={`artifact-card status-${artifact.status}`}>
        <header className="artifact-head">
          <div>
            <div className="artifact-kicker">产物 · {artifactKindLabel(artifact.artifact_type)}</div>
            <h2 className="artifact-title">{artifact.title}</h2>
          </div>
          <span className="artifact-status">{artifactStatusLabel(artifact.status)}</span>
        </header>
        <div className="artifact-body">
          {artifact.summary && <p className="artifact-summary">{artifact.summary}</p>}
          {candidates.length === 0 ? <p className="ctx-empty">暂无候选配方</p> : null}
          {candidates.map((candidate, index) => {
            const components = componentsOf(candidate);
            const params = paramsOf(candidate);
            const report = candidate.validation_report;
            const findings = Array.isArray(report?.findings) ? report.findings : [];
            return (
              <section className="formulation-candidate" key={index}>
                {editing ? (
                  <input
                    aria-label="候选配方名称"
                    className="inline-input formulation-name-input"
                    value={drafts[index]?.name ?? ""}
                    onChange={(event) => updateName(index, event.target.value)}
                  />
                ) : (
                  <h3 className="formulation-name">{candidate.name ?? "候选配方"}</h3>
                )}
                <h4 className="section-label">配方组成</h4>
                {components.length === 0 ? (
                  <p className="ctx-empty">暂无配方组分</p>
                ) : (
                  <table className="result-table formulation-table">
                    <thead>
                      <tr>
                        <th>组分</th>
                        <th>角色</th>
                        <th>配比</th>
                      </tr>
                    </thead>
                    <tbody>
                      {components.map((component, componentIndex) => (
                        <tr key={`${component.name ?? "component"}-${componentIndex}`}>
                          <td>{component.name ?? "—"}</td>
                          <td>{formulationRoleLabel(component.role ?? "")}</td>
                          <td>
                            {editing ? (
                              <input
                                aria-label="配比"
                                type="number"
                                step="0.01"
                                min="0"
                                max="1"
                                className="inline-input ratio-input"
                                value={drafts[index]?.ratios[componentIndex] ?? ""}
                                onChange={(event) =>
                                  updateRatio(index, componentIndex, event.target.value)
                                }
                              />
                            ) : (
                              formatRatio(component.ratio ?? 0)
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
                <h4 className="section-label">工艺参数</h4>
                {params.length === 0 ? (
                  <p className="ctx-empty">暂无工艺参数</p>
                ) : (
                  <ul className="process-params">
                    {params.map((param, paramIndex) => (
                      <li className="param-item" key={param.key}>
                        <span className="param-label">{processParamLabel(param.key)}</span>
                        {editing ? (
                          <input
                            aria-label={`工艺参数 ${processParamLabel(param.key)}`}
                            className="inline-input"
                            value={drafts[index]?.params[paramIndex]?.value ?? ""}
                            onChange={(event) =>
                              updateParam(index, paramIndex, event.target.value)
                            }
                          />
                        ) : (
                          <span className="param-value">
                            {formatParamValue(candidate.process_params?.[param.key])}
                          </span>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
                <h4 className="section-label">规则校验报告</h4>
                <p
                  className={`report-summary ${
                    report?.passed === false ? "failed" : "passed"
                  }`}
                >
                  {reportSummary(report)}
                </p>
                {findings.length > 0 && (
                  <ul className="finding-list">
                    {findings.map((finding, findingIndex) => (
                      <li
                        key={`${finding.rule_key ?? "rule"}-${findingIndex}`}
                        className={`finding ${finding.passed ? "passed" : "failed"} severity-${
                          finding.severity ?? "error"
                        }`}
                      >
                        <span className="finding-category">
                          {ruleCategoryLabel(finding.category ?? "")}
                        </span>
                        <span className="finding-severity">
                          {ruleSeverityLabel(finding.severity ?? "")}
                        </span>
                        <span className="finding-description">
                          {finding.description ?? finding.rule_key ?? "规则"}
                        </span>
                        <span className="finding-status">{findingStatus(finding)}</span>
                        <span className="finding-message">{finding.message ?? ""}</span>
                      </li>
                    ))}
                  </ul>
                )}
              </section>
            );
          })}
        </div>
        {pending && !editing && (
          <div className="artifact-actions">
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={busy}
              onClick={() => onDecide?.("confirm", undefined)}
            >
              确认
            </button>
            <button type="button" className="btn btn-sm" disabled={busy} onClick={startEditing}>
              编辑
            </button>
            <button
              type="button"
              className="btn btn-danger btn-sm"
              disabled={busy}
              onClick={() => onDecide?.("reject", undefined)}
            >
              拒绝
            </button>
          </div>
        )}
        {pending && editing && (
          <div className="artifact-actions">
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={busy || saving}
              onClick={saveEdit}
            >
              保存
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={saving}
              onClick={() => {
                setEditError(null);
                setEditing(false);
              }}
            >
              取消
            </button>
          </div>
        )}
        {editError && (
          <div className="artifact-note danger" role="alert">
            {editError}
          </div>
        )}
        {readOnly && <div className="artifact-note">来自上级会话 · 只读</div>}
        {!readOnly && artifact.status === "approved" && (
          <div className="artifact-note">已确认 · 可作为交接的引用产物</div>
        )}
        {artifact.status === "rejected" && (
          <div className="artifact-note danger">已拒绝 · 不会进入下游</div>
        )}
      </div>
    </article>
  );
}
