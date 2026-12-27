import { createContext } from "react";
import type { FreeViewDataResolution } from "./data";

/** Host bridge every free view reads: authoritative data resolution and the
 * only forwarded action (继续提问) that opens a native confirmation input. */
export interface FreeViewBridge {
  resolveDataRef(refs: string[]): FreeViewDataResolution;
  requestContinueAsking(text: string): void;
}

export const FreeViewContext = createContext<FreeViewBridge | null>(null);
