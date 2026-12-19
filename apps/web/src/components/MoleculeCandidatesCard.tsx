import { useState } from "react";
import type { Artifact, ArtifactAction } from "@sextans/api-client";
import { artifactKindLabel, artifactStatusLabel, propertyLabel } from "../domain";

export interface CandidateEntry {
  molecule_id?: string;
  name?: string | null;
  smiles?: string | null;
  rank?: number;
  score?: number;
  properties?: Record<string, number>;
  rationale?: string;
}

interface CandidateDraft {
  name: string;
  rationale: string;
}

function candidatesOf(artifact: Artifact): CandidateEntry[] {
  const raw = artifact.payload.candidates;
  if (!Array.isArray(raw)) return [];
  return raw.filter((item): item is CandidateEntry => Boolean(item) && typeof item === "object");
}

function PropertyList({ properties }: { properties: Record<string, number> | undefined }) {
  if (!properties || Object.keys(properties).length === 0) return <>—</>;
  return (
    <span className="property-list">
      {Object.entries(properties).map(([key, value]) => (
        <span className="property-item" key={key}>
          {propertyLabel(key)} {value}
        </span>
      ))}
    </span>
  );
}

export function MoleculeCandidatesCard({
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
        rationale: candidate.rationale ?? "",
      })),
    );
    setEditing(true);
  }

  function updateDraft(index: number, field: keyof CandidateDraft, value: string) {
    setDrafts((current) =>
      current.map((draft, i) => (i === index ? { ...draft, [field]: value } : draft)),
    );
  }

  async function saveEdit() {
    const updated = candidates.map((candidate, index) => ({
      ...candidate,
      name: drafts[index]?.name ?? candidate.name ?? "",
      rationale: drafts[index]?.rationale ?? candidate.rationale ?? "",
    }));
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
          {candidates.length === 0 ? (
            <p className="ctx-empty">暂无候选分子</p>
          ) : null}
          <table className="result-table molecule-table">
            <thead>
              <tr>
                <th>排名</th>
                <th>分子编号</th>
                <th>名称</th>
                <th>性质</th>
                <th>排序理由</th>
              </tr>
            </thead>
            <tbody>
              {candidates.map((candidate, index) => (
                <tr key={candidate.molecule_id ?? index}>
                  <td>{candidate.rank ?? index + 1}</td>
                  <td>{candidate.molecule_id ?? "—"}</td>
                  <td>
                    {editing ? (
                      <input
                        aria-label="名称"
                        className="inline-input"
                        value={drafts[index]?.name ?? ""}
                        onChange={(event) => updateDraft(index, "name", event.target.value)}
                      />
                    ) : (
                      candidate.name ?? "—"
                    )}
                  </td>
                  <td>
                    <PropertyList properties={candidate.properties} />
                  </td>
                  <td>
                    {editing ? (
                      <input
                        aria-label="排序理由"
                        className="inline-input"
                        value={drafts[index]?.rationale ?? ""}
                        onChange={(event) => updateDraft(index, "rationale", event.target.value)}
                      />
                    ) : (
                      candidate.rationale ?? "—"
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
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
        {readOnly && (
          <div className="artifact-note">来自上级会话 · 只读</div>
        )}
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
