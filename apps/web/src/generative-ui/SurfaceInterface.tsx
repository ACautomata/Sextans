// Renders a generated interface bound to one context/collaboration detail
// surface. The native host component always keeps its authoritative status and
// raw diagnostics; this component only replaces or supplements the detail body
// when a validated, correctly bound interface exists for the current task.
import { useState } from "react";
import type { InterfaceSurface } from "@sextans/api-client";
import {
  GENERATED_INTERFACE_FALLBACK_TEXT,
  GeneratedInterface,
  businessReason,
} from "./GeneratedInterface";
import type { FreeViewDataResolver } from "./free-view/data";
import { descriptorSurface, surfaceBindingMatched } from "./surface";
import type { GeneratedInterfaceRecord } from "./types";
import { validateInterface } from "./validate";

export interface SurfaceInterfaceProps {
  surface: InterfaceSurface;
  interfaces?: readonly GeneratedInterfaceRecord[];
  sessionId?: string | null;
  onContinueAsking?: (text: string) => void | boolean | Promise<void | boolean>;
  resolveFreeViewData?: FreeViewDataResolver;
  onRenderError?: () => void;
}

/** Latest interface record targeting this detail surface (message records excluded). */
export function surfaceInterfaceFor(
  surface: InterfaceSurface,
  interfaces: readonly GeneratedInterfaceRecord[] = [],
): GeneratedInterfaceRecord | null {
  if (surface === "message") return null;
  for (let index = interfaces.length - 1; index >= 0; index -= 1) {
    const record = interfaces[index];
    if (descriptorSurface(record.descriptor) === surface) return record;
  }
  return null;
}

/** True when this surface should render a validated interface bound to the current task. */
export function surfaceInterfaceRenderable(
  surface: InterfaceSurface,
  interfaces: readonly GeneratedInterfaceRecord[] = [],
  sessionId: string | null = null,
): boolean {
  const record = surfaceInterfaceFor(surface, interfaces);
  if (!record || record.decision !== "allow") return false;
  const validation = validateInterface(record.descriptor);
  if (!validation.ok) return false;
  return surfaceBindingMatched(surface, validation.dataRefs, sessionId);
}

export interface SurfaceReplacement {
  /** True while a validated interface replaces the native detail body. */
  replaced: boolean;
  /** True after the current interface failed to render at runtime. */
  renderFailed: boolean;
  /** Reports a runtime render failure so the host restores its native detail. */
  onRenderError: () => void;
}

/**
 * Tracks whether a surface's generated interface currently replaces the native
 * detail. A runtime render failure for that interface flips it back to native.
 */
export function useSurfaceReplacement(
  surface: InterfaceSurface,
  interfaces: readonly GeneratedInterfaceRecord[] = [],
  sessionId: string | null = null,
): SurfaceReplacement {
  const record = surfaceInterfaceFor(surface, interfaces);
  const interfaceId = record?.interfaceId ?? null;
  const [failedInterfaceId, setFailedInterfaceId] = useState<string | null>(null);
  const renderable = surfaceInterfaceRenderable(surface, interfaces, sessionId);
  const renderFailed = renderable && interfaceId !== null && failedInterfaceId === interfaceId;
  return {
    replaced: renderable && !renderFailed,
    renderFailed,
    onRenderError: () => setFailedInterfaceId(interfaceId),
  };
}

export function SurfaceInterface({
  surface,
  interfaces = [],
  sessionId = null,
  onContinueAsking,
  resolveFreeViewData,
  onRenderError,
}: SurfaceInterfaceProps) {
  const record = surfaceInterfaceFor(surface, interfaces);
  if (!record || record.decision === "deny") return null;
  if (record.decision === "allow") {
    const validation = validateInterface(record.descriptor);
    if (validation.ok && surfaceBindingMatched(surface, validation.dataRefs, sessionId)) {
      return (
        <div
          className="generated-surface"
          data-generated-surface={surface}
          data-surface-state="openui"
        >
          <GeneratedInterface
            record={record}
            onContinueAsking={onContinueAsking}
            resolveFreeViewData={resolveFreeViewData}
            onRenderError={onRenderError}
          />
        </div>
      );
    }
  }
  const fallbackText =
    record.decision === "downgrade"
      ? businessReason(record.reason)
      : GENERATED_INTERFACE_FALLBACK_TEXT;
  return (
    <div
      className="generated-interface-fallback"
      data-generated-interface="fallback"
      data-generated-surface={surface}
      data-surface-state="fallback"
    >
      <p>{fallbackText}</p>
    </div>
  );
}
