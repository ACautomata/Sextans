import { useState } from "react";
import type { Artifact, ArtifactAction, ExportFormat } from "@sextans/api-client";
import { artifactKindLabel, artifactStatusLabel } from "../domain";

export interface ExperimentPlanSectionEntry {
  title?: string;
  content?: string;
}

export interface ExperimentPlanStepEntry {
  order?: number;
  title?: string;
  description?: string;
  duration_min?: number | null;
}

export interface ExperimentPlanMaterialEntry {
  name?: string;
  role?: string;
  ratio?: number | null;
  amount?: number | null;
  unit?: string;
  note?: string;
}

interface SectionDraft {
  title: string;
  content: string;
}

interface StepDraft {
  title: string;
  description: string;
  duration: string;
}

interface MaterialDraft {
  name: string;
  role: string;
  ratio: string;
  amount: string;
  unit: string;
  note: string;
}

interface PlanDraft {
  title: string;
  sections: SectionDraft[];
  steps: StepDraft[];
  materials: MaterialDraft[];
}

function recordsOf<T>(value: unknown): T[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is T => Boolean(item) && typeof item === "object");
}

function textOf(value: unknown): string {
  return typeof value === "string" ? value : value === null || value === undefined ? "" : String(value);
}

function numberText(value: unknown): string {
  return typeof value === "number" && Number.isFinite(value) ? String(value) : "";
}

function parseNumber(raw: string): number | null {
  const trimmed = raw.trim();
  if (trimmed === "") return null;
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) ? parsed : null;
}

function validateDraft(draft: PlanDraft): string | null {
  if (draft.title.trim() === "") return "实验方案标题不能为空";
  for (const step of draft.steps) {
    const raw = step.duration.trim();
    if (raw === "") continue;
    const duration = Number(raw);
    if (!Number.isFinite(duration) || !Number.isInteger(duration) || duration < 0) {
      return "步骤耗时必须是不小于 0 的整数分钟";
    }
  }
  for (const material of draft.materials) {
    const ratioRaw = material.ratio.trim();
    if (ratioRaw !== "") {
      const ratio = Number(ratioRaw);
      if (!Number.isFinite(ratio) || ratio < 0 || ratio > 1) {
        return "物料配比必须在 0 到 1 之间";
      }
    }
    const amountRaw = material.amount.trim();
    if (amountRaw !== "") {
      const amount = Number(amountRaw);
      if (!Number.isFinite(amount) || amount < 0) {
        return "物料用量必须是不小于 0 的数字";
      }
    }
  }
  return null;
}

function formatRatio(ratio: unknown): string {
  if (typeof ratio !== "number" || !Number.isFinite(ratio)) return "—";
  const rounded = Math.round(ratio * 1000) / 10;
  return `${Number.isInteger(rounded) ? rounded.toFixed(0) : rounded.toFixed(1)}%`;
}

function formatAmount(amount: unknown): string {
  if (typeof amount !== "number" || !Number.isFinite(amount)) return "—";
  return String(amount);
}

export function ExperimentPlanCard({
  artifact,
  onDecide,
  onExport,
  busy = false,
  exporting = null,
  exportError = null,
  readOnly = false,
}: {
  artifact: Artifact;
  onDecide?: (
    action: ArtifactAction,
    payload?: Record<string, unknown>,
  ) => void | Promise<boolean>;
  onExport?: (format: ExportFormat) => void;
  busy?: boolean;
  exporting?: ExportFormat | null;
  exportError?: string | null;
  readOnly?: boolean;
}) {
  const payload = artifact.payload;
  const sections = recordsOf<ExperimentPlanSectionEntry>(payload.sections);
  const steps = recordsOf<ExperimentPlanStepEntry>(payload.steps);
  const materials = recordsOf<ExperimentPlanMaterialEntry>(payload.bill_of_materials);
  const evidenceRefs = Array.isArray(payload.evidence_refs)
    ? payload.evidence_refs.filter((item): item is string => typeof item === "string")
    : [];
  const templateName = textOf(payload.template_name);
  const templateVersion = payload.template_version;
  const objective = textOf(payload.objective);
  const [editing, setEditing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [editError, setEditError] = useState<string | null>(null);
  const [draft, setDraft] = useState<PlanDraft>({
    title: "",
    sections: [],
    steps: [],
    materials: [],
  });
  const pending = artifact.status === "pending_review" && !readOnly;
  const exportingAny = exporting !== null;

  function startEditing() {
    setEditError(null);
    setDraft({
      title: artifact.title,
      sections: sections.map((section) => ({
        title: textOf(section.title),
        content: textOf(section.content),
      })),
      steps: steps.map((step) => ({
        title: textOf(step.title),
        description: textOf(step.description),
        duration: numberText(step.duration_min),
      })),
      materials: materials.map((material) => ({
        name: textOf(material.name),
        role: textOf(material.role),
        ratio: numberText(material.ratio),
        amount: numberText(material.amount),
        unit: textOf(material.unit) || "g",
        note: textOf(material.note),
      })),
    });
    setEditing(true);
  }

  function updateSection(index: number, field: keyof SectionDraft, value: string) {
    setDraft((current) => ({
      ...current,
      sections: current.sections.map((section, i) =>
        i === index ? { ...section, [field]: value } : section,
      ),
    }));
  }

  function updateStep(index: number, field: keyof StepDraft, value: string) {
    setDraft((current) => ({
      ...current,
      steps: current.steps.map((step, i) => (i === index ? { ...step, [field]: value } : step)),
    }));
  }

  function updateMaterial(index: number, field: keyof MaterialDraft, value: string) {
    setDraft((current) => ({
      ...current,
      materials: current.materials.map((material, i) =>
        i === index ? { ...material, [field]: value } : material,
      ),
    }));
  }

  async function saveEdit() {
    const problem = validateDraft(draft);
    if (problem) {
      setEditError(problem);
      return;
    }
    const updated = {
      ...payload,
      title: draft.title.trim(),
      sections: draft.sections.map((section) => ({
        title: section.title,
        content: section.content,
      })),
      steps: draft.steps.map((step, index) => ({
        order: index + 1,
        title: step.title,
        description: step.description,
        duration_min: parseNumber(step.duration),
      })),
      bill_of_materials: draft.materials.map((material) => ({
        name: material.name,
        role: material.role,
        ratio: parseNumber(material.ratio),
        amount: parseNumber(material.amount),
        unit: material.unit,
        note: material.note,
      })),
    };
    setEditError(null);
    setSaving(true);
    try {
      const result = await onDecide?.("edit", updated);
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

  const versionLabel =
    typeof templateVersion === "number" ? `（v${templateVersion}）` : "";

  return (
    <article className="msg msg-artifact">
      <div className={`artifact-card status-${artifact.status}`}>
        <header className="artifact-head">
          <div>
            <div className="artifact-kicker">产物 · {artifactKindLabel(artifact.artifact_type)}</div>
            {editing ? (
              <input
                aria-label="实验方案标题"
                className="inline-input plan-title-input"
                value={draft.title}
                onChange={(event) =>
                  setDraft((current) => ({ ...current, title: event.target.value }))
                }
              />
            ) : (
              <h2 className="artifact-title">{artifact.title}</h2>
            )}
          </div>
          <span className="artifact-status">{artifactStatusLabel(artifact.status)}</span>
        </header>
        <div className="artifact-body">
          {artifact.summary && <p className="artifact-summary">{artifact.summary}</p>}
          {templateName && (
            <p className="plan-meta">
              模板：{templateName}
              {versionLabel}
            </p>
          )}
          {objective && <p className="plan-objective">实验目的：{objective}</p>}
          <h3 className="section-label">章节</h3>
          {sections.length === 0 ? (
            <p className="ctx-empty">暂无章节</p>
          ) : (
            <div className="plan-sections">
              {sections.map((section, index) => (
                <section className="plan-section" key={index}>
                  {editing ? (
                    <>
                      <input
                        aria-label={`章节标题 ${index + 1}`}
                        className="inline-input"
                        value={draft.sections[index]?.title ?? ""}
                        onChange={(event) => updateSection(index, "title", event.target.value)}
                      />
                      <textarea
                        aria-label={`章节内容 ${index + 1}`}
                        className="inline-input plan-textarea"
                        rows={3}
                        value={draft.sections[index]?.content ?? ""}
                        onChange={(event) => updateSection(index, "content", event.target.value)}
                      />
                    </>
                  ) : (
                    <>
                      <h4 className="plan-section-title">{section.title ?? "章节"}</h4>
                      {textOf(section.content)
                        .split("\n")
                        .map((line, lineIndex) => (
                          <p className="plan-section-line" key={lineIndex}>
                            {line}
                          </p>
                        ))}
                    </>
                  )}
                </section>
              ))}
            </div>
          )}
          <h3 className="section-label">实验步骤</h3>
          {steps.length === 0 ? (
            <p className="ctx-empty">暂无实验步骤</p>
          ) : (
            <ol className="plan-steps">
              {steps.map((step, index) => (
                <li className="plan-step" key={index}>
                  {editing ? (
                    <>
                      <input
                        aria-label={`步骤标题 ${index + 1}`}
                        className="inline-input"
                        value={draft.steps[index]?.title ?? ""}
                        onChange={(event) => updateStep(index, "title", event.target.value)}
                      />
                      <textarea
                        aria-label={`步骤说明 ${index + 1}`}
                        className="inline-input plan-textarea"
                        rows={2}
                        value={draft.steps[index]?.description ?? ""}
                        onChange={(event) => updateStep(index, "description", event.target.value)}
                      />
                      <input
                        aria-label={`步骤耗时 ${index + 1}`}
                        type="number"
                        min="0"
                        className="inline-input plan-duration-input"
                        value={draft.steps[index]?.duration ?? ""}
                        onChange={(event) => updateStep(index, "duration", event.target.value)}
                      />
                    </>
                  ) : (
                    <>
                      <div className="plan-step-title">
                        {step.order ?? index + 1}. {step.title ?? "步骤"}
                        {typeof step.duration_min === "number" && (
                          <span className="plan-step-duration">
                            预计耗时：{step.duration_min} 分钟
                          </span>
                        )}
                      </div>
                      {step.description && (
                        <p className="plan-step-description">{step.description}</p>
                      )}
                    </>
                  )}
                </li>
              ))}
            </ol>
          )}
          <h3 className="section-label">物料清单</h3>
          {materials.length === 0 ? (
            <p className="ctx-empty">暂无物料清单</p>
          ) : (
            <table className="result-table plan-bom-table">
              <thead>
                <tr>
                  <th>物料</th>
                  <th>角色</th>
                  <th>配比</th>
                  <th>用量</th>
                  <th>单位</th>
                  <th>备注</th>
                </tr>
              </thead>
              <tbody>
                {materials.map((material, index) => (
                  <tr key={`${material.name ?? "material"}-${index}`}>
                    <td>
                      {editing ? (
                        <input
                          aria-label={`物料名称 ${index + 1}`}
                          className="inline-input"
                          value={draft.materials[index]?.name ?? ""}
                          onChange={(event) => updateMaterial(index, "name", event.target.value)}
                        />
                      ) : (
                        material.name ?? "—"
                      )}
                    </td>
                    <td>
                      {editing ? (
                        <input
                          aria-label={`物料角色 ${index + 1}`}
                          className="inline-input"
                          value={draft.materials[index]?.role ?? ""}
                          onChange={(event) => updateMaterial(index, "role", event.target.value)}
                        />
                      ) : (
                        material.role || "—"
                      )}
                    </td>
                    <td>
                      {editing ? (
                        <input
                          aria-label={`物料配比 ${index + 1}`}
                          type="number"
                          step="0.01"
                          min="0"
                          max="1"
                          className="inline-input ratio-input"
                          value={draft.materials[index]?.ratio ?? ""}
                          onChange={(event) => updateMaterial(index, "ratio", event.target.value)}
                        />
                      ) : (
                        formatRatio(material.ratio)
                      )}
                    </td>
                    <td>
                      {editing ? (
                        <input
                          aria-label={`物料用量 ${index + 1}`}
                          type="number"
                          step="0.01"
                          min="0"
                          className="inline-input"
                          value={draft.materials[index]?.amount ?? ""}
                          onChange={(event) => updateMaterial(index, "amount", event.target.value)}
                        />
                      ) : (
                        formatAmount(material.amount)
                      )}
                    </td>
                    <td>
                      {editing ? (
                        <input
                          aria-label={`物料单位 ${index + 1}`}
                          className="inline-input"
                          value={draft.materials[index]?.unit ?? ""}
                          onChange={(event) => updateMaterial(index, "unit", event.target.value)}
                        />
                      ) : (
                        material.unit || "g"
                      )}
                    </td>
                    <td>{material.note || "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {evidenceRefs.length > 0 && (
            <>
              <h3 className="section-label">文献依据</h3>
              <ul className="plan-evidence">
                {evidenceRefs.map((ref) => (
                  <li key={ref}>{ref}</li>
                ))}
              </ul>
            </>
          )}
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
