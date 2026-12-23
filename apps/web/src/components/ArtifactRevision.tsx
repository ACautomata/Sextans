import type { Artifact } from "@sextans/api-client";

export function ArtifactRevision({ artifact }: { artifact: Artifact }) {
  const evidenceCount = (artifact.refs ?? []).filter((ref) => ref !== artifact.id).length;
  const details = [
    artifact.supersedes_artifact_id ? `替代版本 ${artifact.supersedes_artifact_id}` : null,
    `${evidenceCount} 条依据`,
  ].filter(Boolean).join(" · ");
  return (
    <p className="artifact-note">
      版本 {artifact.revision ?? 1} · {details}
    </p>
  );
}
