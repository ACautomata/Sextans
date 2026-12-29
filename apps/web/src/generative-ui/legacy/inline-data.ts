// Deterministic inline-data detection for legacy free views, used only by the
// legacy frontend validator (legacy/validate.ts) for archived interfaces.
// New interfaces and the backend presentation gate never call it.
// It flags task data / scientific values / SMILES / coordinates embedded in the
// model HTML instead of read from window.__SEXTANS_DATA__, while staying narrow
// enough that layout CSS and rendering scripts pass.

export type InlineFreeViewDataKind =
  | "coordinates"
  | "atom_literal"
  | "smiles_geometry"
  | "inline_data"
  | "smiles"
  | "scientific_value";

export interface InlineFreeViewDataFinding {
  kind: InlineFreeViewDataKind;
}

const SCRIPT_STYLE_BLOCK = /<(script|style)\b[^>]*>.*?<\/\1\s*>/gis;
const SVG_BLOCK = /<svg\b[^>]*>.*?<\/svg\s*>/gis;
const TAG = /<[^>]*>/g;
const ENTITY = /&(?:#x[0-9a-fA-F]+|#\d+|[a-zA-Z]+);/g;

const QUOTED = /"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)'|`([^`\\]*)`/g;
const TRIPLE = /\[\s*(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)\s*\]/g;
const XYZ_OBJECT =
  /\{\s*["']?x["']?\s*:\s*-?\d+\.\d+\s*,\s*["']?y["']?\s*:\s*-?\d+\.\d+\s*,\s*["']?z["']?\s*:\s*-?\d+\.\d+\s*\}/;
const VECTOR_CALL =
  /\b(?:Vector3|vec3|set)\s*\(\s*-?\d+\.\d+\s*,\s*-?\d+\.\d+\s*,\s*-?\d+\.\d+\s*\)/;
const NESTED_NUMERIC_ARRAY = /\[\s*\[[^[\]]*\d[^[\]]*\]\s*,\s*\[[^[\]]*\d[^[\]]*\]/;
const FLAT_NUMERIC_ARRAY = /\[\s*-?\d+(?:\.\d+)?(?:\s*,\s*-?\d+(?:\.\d+)?){3,}\s*\]/g;
const OBJECT_RECORD_PAIR = /\[\s*\{([^{}]*)\}\s*,\s*\{([^{}]*)\}/g;
const NUMBER = /-?\d+(?:\.\d+)?/g;
const KEY_VALUE = /[A-Za-z_$][\w$]*\s*:|["'][^"']+["']\s*:/;
const SCIENTIFIC_TEXT = /-?\d+\.\d{2,}/;
const ATOM_LITERAL =
  /["'](?:Cl|Br|Si|H|C|N|O|S|P|F|I)["']\s*,\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?/;
const ATOM_OBJECT =
  /\{(?=[^{}]{0,200}(?:element|elem|symbol)\s*:\s*["'][A-Za-z]{1,2}["'])(?=[^{}]{0,200}["']?x["']?\s*:\s*-?\d)(?=[^{}]{0,200}["']?y["']?\s*:\s*-?\d)(?=[^{}]{0,200}["']?z["']?\s*:\s*-?\d)[^{}]{0,220}\}/;
const FLOAT32_LITERAL_ALL = /new\s+Float32Array\s*\(\s*\[([^\]]*)\]\s*\)/g;
const XYZ_LINE =
  /\b(?:Cl|Br|Si|H|C|N|O|S|P|F|I)\s+-?\d+\.\d{3,}\s+-?\d+\.\d{3,}\s+-?\d+\.\d{3,}\b/;
const MOL_COORDS =
  /-?\d+\.\d{3,}\s+-?\d+\.\d{3,}\s+-?\d+\.\d{3,}\s+(?:Cl|Br|Si|H|C|N|O|S|P|F|I)\b/;
const SCRIPT_BLOCK = /<script\b[^>]*>([\s\S]*?)<\/script\s*>/gi;
const SMILES_FORMAT_MODEL = /\baddModels?\s*\([^)]{0,300},\s*["'](?:smi|smiles)["']\s*\)/i;
const SMILES_GEOMETRY_TOOL =
  /\b(?:RDKit|rdkit|MolFromSmiles|smilesToMol|SmilesParser|embedMolecule|generate3DCoordinates)\b/;

const SMILES_ALLOWED = /^[A-Za-z0-9@+\-[\]()=#$%\\/]+$/;
const ATOM = /Cl|Br|Si|Se|Na|Li|Mg|Ca|Zn|Fe|Cu|Al|[BCNOPSFIbcnos]/g;
const SMILES_PUNCTUATION = new Set(Array.from("0123456789()[]=#$@+-/%\\"));
const SMILES_STOPWORDS = new Set([
  "CSS",
  "FPS",
  "INFO",
  "BIOS",
  "SON",
  "CON",
  "ION",
  "COON",
  "ONION",
  "NOON",
]);

function visibleText(html: string): string {
  return html
    .replace(SCRIPT_STYLE_BLOCK, " ")
    .replace(SVG_BLOCK, " ")
    .replace(TAG, " ")
    .replace(ENTITY, " ");
}

function decimalDigits(value: string): number {
  const dot = value.indexOf(".");
  return dot === -1 ? 0 : value.length - dot - 1;
}

function hasCoordinates(html: string): boolean {
  const triples = Array.from(html.matchAll(TRIPLE), (match) => match);
  if (triples.length >= 2) return true;
  for (const match of triples) {
    const max = Math.max(
      decimalDigits(match[1]),
      decimalDigits(match[2]),
      decimalDigits(match[3]),
    );
    if (max >= 4) return true;
  }
  if (XYZ_OBJECT.test(html) || VECTOR_CALL.test(html)) return true;
  return XYZ_LINE.test(html) || MOL_COORDS.test(html);
}

function hasAtomLiteral(html: string): boolean {
  if (ATOM_LITERAL.test(html) || ATOM_OBJECT.test(html)) return true;
  for (const match of html.matchAll(FLOAT32_LITERAL_ALL)) {
    const numbers = match[1]?.match(NUMBER) ?? [];
    if (numbers.length >= 6) return true;
  }
  return false;
}

function scriptText(html: string): string {
  const parts: string[] = [];
  for (const match of html.matchAll(SCRIPT_BLOCK)) parts.push(match[1] ?? "");
  return parts.join(" ");
}

function hasSmilesGeometry(html: string): boolean {
  const script = scriptText(html);
  return SMILES_FORMAT_MODEL.test(script) || SMILES_GEOMETRY_TOOL.test(script);
}

function hasNumericDataLiteral(html: string): boolean {
  if (NESTED_NUMERIC_ARRAY.test(html)) return true;
  for (const match of html.matchAll(FLAT_NUMERIC_ARRAY)) {
    if (match[0].includes(".")) return true;
  }
  for (const match of html.matchAll(OBJECT_RECORD_PAIR)) {
    const first = match[1] ?? "";
    const second = match[2] ?? "";
    if (!KEY_VALUE.test(first) || !KEY_VALUE.test(second)) continue;
    const numbers = [...(first.match(NUMBER) ?? []), ...(second.match(NUMBER) ?? [])];
    if (numbers.length >= 2) return true;
  }
  return false;
}

function looksLikeSmiles(value: string): boolean {
  const token = value.trim();
  if (token.length < 3 || token.length > 256) return false;
  if (!SMILES_ALLOWED.test(token)) return false;
  if (SMILES_STOPWORDS.has(token.toUpperCase())) return false;
  const atoms = token.match(ATOM) ?? [];
  if (atoms.length < 2) return false;
  const remainder = token.replace(ATOM, "");
  for (const char of remainder) {
    if (!SMILES_PUNCTUATION.has(char)) return false;
  }
  const upper = atoms.filter((atom) => atom[0] === atom[0].toUpperCase());
  const lower = atoms.filter((atom) => atom[0] === atom[0].toLowerCase());
  const hasDigit = /\d/.test(token);
  const hasBracket = token.includes("[") || token.includes("]");
  const hasBond = token.includes("=") || token.includes("#");
  const hasBranch = token.includes("(") && token.includes(")");
  if (hasBracket) return true;
  if (upper.length >= 2 && (hasDigit || hasBond || hasBranch)) return true;
  if (upper.length >= 3 && lower.length === 0) return true;
  return lower.length >= 4 && hasDigit && upper.length === 0;
}

function hasSmiles(html: string): boolean {
  for (const match of html.matchAll(QUOTED)) {
    const value = match[1] ?? match[2] ?? match[3] ?? "";
    if (value && looksLikeSmiles(value)) return true;
  }
  for (const token of visibleText(html).split(/\s+/)) {
    const cleaned = token.replace(/^[，。；：、（）()[\]{}<>"'.,;:!]+|[，。；：、（）()[\]{}<>"'.,;:!]+$/g, "");
    if (looksLikeSmiles(cleaned)) return true;
  }
  return false;
}

export function detectInlineFreeViewData(html: string): InlineFreeViewDataFinding | null {
  if (hasCoordinates(html)) return { kind: "coordinates" };
  if (hasAtomLiteral(html)) return { kind: "atom_literal" };
  if (hasSmilesGeometry(html)) return { kind: "smiles_geometry" };
  if (hasNumericDataLiteral(html)) return { kind: "inline_data" };
  if (hasSmiles(html)) return { kind: "smiles" };
  if (SCIENTIFIC_TEXT.test(visibleText(html))) return { kind: "scientific_value" };
  return null;
}
