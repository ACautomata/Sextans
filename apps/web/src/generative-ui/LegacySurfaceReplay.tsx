// Read-only replay of archived detail-surface records from before #177.
// Native regions never hand their content over to these interfaces; the host
// passes only records rebuilt from the raw archive and native detail stays mounted.
import type { InterfaceSurface } from "@sextans/api-client";
import { GeneratedInterface } from "./GeneratedInterface";
import type { FreeViewDataResolver } from "./legacy/data";
import { descriptorSurface, surfaceBindingMatched } from "./surface";
import type { GeneratedInterfaceRecord } from "./types";
import { validateLegacyInterface } from "./legacy/validate";

export interface LegacySurfaceReplayProps {
  surface: InterfaceSurface;
  interfaces?: readonly GeneratedInterfaceRecord[];
  sessionId?: string | null;
  onContinueAsking?: (text: string) => void | boolean | Promise<void | boolean>;
  resolveFreeViewData?: FreeViewDataResolver;
}

/** Validated archived detail-surface records for one region of the current task. */
export function legacySurfaceInterfacesFor(
  surface: InterfaceSurface,
  interfaces: readonly GeneratedInterfaceRecord[] = [],
  sessionId: string | null = null,
): GeneratedInterfaceRecord[] {
  if (surface === "message") return [];
  return interfaces.filter((record) => {
    if (descriptorSurface(record.descriptor) !== surface || record.decision === "deny") {
      return false;
    }
    const validation = validateLegacyInterface(record.descriptor);
    if (!validation.ok) return false;
    return surfaceBindingMatched(surface, validation.dataRefs, sessionId);
  });
}

export function LegacySurfaceReplay({
  surface,
  interfaces = [],
  sessionId = null,
  onContinueAsking,
  resolveFreeViewData,
}: LegacySurfaceReplayProps) {
  const records = legacySurfaceInterfacesFor(surface, interfaces, sessionId);
  if (records.length === 0) return null;
  return (
    <div
      className="legacy-surface-replay"
      data-legacy-surface-replay={surface}
      aria-label="历史生成明细只读回放"
    >
      <p className="ctx-meta">历史生成明细（只读回放）</p>
      {records.map((record) => (
        <GeneratedInterface
          key={record.interfaceId}
          record={record}
          onContinueAsking={onContinueAsking}
          resolveFreeViewData={resolveFreeViewData}
        />
      ))}
    </div>
  );
}
