// Data-reference bridge for free views. The HtmlView override requires a
// dataRef; resolving an authoritative record and detecting inline task data is
// issue #153. This module reserves the resolver contract and validates only the
// reference shape so #153 can plug authoritative resolution in without
// changing the adapter component.

export type FreeViewDataRef = string | string[];

export interface FreeViewDataResolution {
  ok: boolean;
  data: unknown;
}

export type FreeViewDataResolver = (refs: string[]) => FreeViewDataResolution;

export const FREE_VIEW_DATA_REF_MAX = 8;
export const FREE_VIEW_DATA_REF_MAX_CHARS = 256;

/** Normalizes a dataRef prop to a non-empty list of reference ids, or null. */
export function normalizeDataRef(value: unknown): string[] | null {
  const raw = Array.isArray(value) ? value : [value];
  if (raw.length === 0 || raw.length > FREE_VIEW_DATA_REF_MAX) return null;
  const refs: string[] = [];
  for (const item of raw) {
    if (typeof item !== "string") return null;
    const trimmed = item.trim();
    if (!trimmed || trimmed.length > FREE_VIEW_DATA_REF_MAX_CHARS) return null;
    if (hasControlCharacter(trimmed)) return null;
    if (!refs.includes(trimmed)) refs.push(trimmed);
  }
  return refs.length > 0 ? refs : null;
}

function hasControlCharacter(value: string): boolean {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code <= 0x1f || code === 0x7f) return true;
  }
  return false;
}

/** Placeholder resolver until issue #153 injects authoritative task records. */
export function emptyFreeViewDataResolver(): FreeViewDataResolution {
  return { ok: true, data: null };
}
