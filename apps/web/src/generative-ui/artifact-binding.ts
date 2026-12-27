// Associates generated interfaces with the artifact their free view reads via
// `dataRef: "artifact:<artifact_id>"`. The binding is derived only from the
// program's literal dataRef arguments and the artifact's stable id, so a
// generated interface is never mixed up between multiple artifacts/records.
import type { FreeViewDataResolver } from "./free-view/data";
import { parseDataRef } from "./free-view/data";
import { freeViewLiteralDataRefs } from "./program-source";
import type { GeneratedInterfaceRecord } from "./types";

export interface ArtifactGeneratedDisplay {
  record: GeneratedInterfaceRecord;
  onContinueAsking?: (text: string) => void | boolean | Promise<void | boolean>;
  resolveFreeViewData?: FreeViewDataResolver;
}

export interface ArtifactInterfaceBinding {
  /** Exactly one artifact => the latest generated interface bound to that artifact. */
  byArtifactId: Map<string, GeneratedInterfaceRecord>;
  /** Interfaces that are not bound to a single current artifact. */
  standalone: GeneratedInterfaceRecord[];
}

/** Artifact ids referenced by a program's free-view dataRef literals (deduplicated). */
function artifactDataRefIds(program: string): string[] {
  const ids: string[] = [];
  for (const ref of freeViewLiteralDataRefs(program)) {
    const parsed = parseDataRef(ref);
    if (!parsed || parsed.kind !== "artifact") continue;
    if (!ids.includes(parsed.recordId)) ids.push(parsed.recordId);
  }
  return ids;
}

/**
 * Binds interfaces that reference exactly one current artifact to that artifact
 * (the latest interface wins). Interfaces referencing several artifacts or none
 * stay standalone so one view can never hijack unrelated artifact cards.
 */
export function bindArtifactInterfaces(
  records: readonly GeneratedInterfaceRecord[],
  artifacts: readonly { id: string }[],
): ArtifactInterfaceBinding {
  const artifactIds = new Set(artifacts.map((artifact) => artifact.id));
  const byArtifactId = new Map<string, GeneratedInterfaceRecord>();
  const standalone: GeneratedInterfaceRecord[] = [];
  for (const record of records) {
    const ids = artifactDataRefIds(record.descriptor.program);
    if (ids.length === 1 && artifactIds.has(ids[0])) {
      byArtifactId.set(ids[0], record);
    } else {
      standalone.push(record);
    }
  }
  return { byArtifactId, standalone };
}
