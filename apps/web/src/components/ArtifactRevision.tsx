import type { Artifact } from "@sextans/api-client";

export function ArtifactRevision({ artifact }: { artifact: Artifact }) {
  const revision = artifact.revision ?? 1;
  const supersedes = artifact.supersedes_artifact_id;
  if (revision <= 1 && !supersedes) return null;
  return (
    <p className="artifact-note ctx-inline">
      {revision > 1 && <span>版本 {revision}</span>}
      {supersedes && <span>替代版本 {supersedes}</span>}
    </p>
  );
}
