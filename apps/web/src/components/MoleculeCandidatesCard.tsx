import { useState } from "react";
import type { Artifact } from "@sextans/api-client";
import { propertyLabel } from "../domain";
import type { ArtifactGeneratedDisplay } from "../generative-ui/artifact-binding";
import { ArtifactCardShell } from "./ArtifactCardShell";
import { ArtifactDisplayBody } from "./ArtifactDisplayBody";
import { ArtifactRevision } from "./ArtifactRevision";
import { ArtifactValidationReport } from "./ArtifactValidationReport";
import { useArtifactEdit, type ArtifactDecideHandler } from "./useArtifactEdit";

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
  generated = null,
}: {
  artifact: Artifact;
  onDecide?: ArtifactDecideHandler;
  busy?: boolean;
  readOnly?: boolean;
  generated?: ArtifactGeneratedDisplay | null;
}) {
  const candidates = candidatesOf(artifact);
  const { editing, saving, editError, beginEditing, cancelEditing, submitEdit } =
    useArtifactEdit(onDecide);
  const [drafts, setDrafts] = useState<CandidateDraft[]>([]);
  const confirmable = artifact.validation_state !== "failed" && artifact.validation_state !== "indeterminate";

  function startEditing() {
    beginEditing(() => {
      setDrafts(
        candidates.map((candidate) => ({
          name: candidate.name ?? "",
          rationale: candidate.rationale ?? "",
        })),
      );
    });
  }

  function updateDraft(index: number, field: keyof CandidateDraft, value: string) {
    setDrafts((current) =>
      current.map((draft, i) => (i === index ? { ...draft, [field]: value } : draft)),
    );
  }

  function saveEdit() {
    return submitEdit(
      () => null,
      () => {
        const updated = candidates.map((candidate, index) => ({
          ...candidate,
          name: drafts[index]?.name ?? candidate.name ?? "",
          rationale: drafts[index]?.rationale ?? candidate.rationale ?? "",
        }));
        return { ...artifact.payload, candidates: updated };
      },
    );
  }

  const nativeBody = (editing: boolean) => (
    <>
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

    </>
  );

  return (
    <ArtifactCardShell
      kind={artifact.artifact_type}
      title={artifact.title}
      status={artifact.status}
      confirmable={confirmable}
      busy={busy}
      editing={editing}
      saving={saving}
      readOnly={readOnly}
      editError={editError}
      revision={<ArtifactRevision artifact={artifact} />}
      validation={<ArtifactValidationReport artifact={artifact} />}
      onConfirm={() => onDecide?.("confirm", undefined)}
      onEdit={startEditing}
      onReject={() => onDecide?.("reject", undefined)}
      onSaveEdit={saveEdit}
      onCancelEdit={cancelEditing}
    >
      <ArtifactDisplayBody display={generated} editing={editing} renderNative={nativeBody} />
    </ArtifactCardShell>
  );
}
