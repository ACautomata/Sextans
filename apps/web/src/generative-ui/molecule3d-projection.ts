// Pure, deterministic 3D projection helpers for the controlled Molecule3D
// component. No DOM measurement, clock, randomness or network access: the same
// conformation and view angles always produce the same projection.

export interface MoleculeAtom {
  element: string;
  x: number;
  y: number;
  z: number;
}

export interface MoleculeBond {
  a: number;
  b: number;
  order: number;
  aromatic?: boolean;
}

export interface ProjectedAtom {
  index: number;
  element: string;
  sourceX: number;
  sourceY: number;
  sourceZ: number;
  cx: number;
  cy: number;
  depth: number;
  radius: number;
  color: string;
  labelColor: string;
}

export interface ProjectedBond {
  key: string;
  a: number;
  b: number;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  order: number;
  aromatic: boolean;
  depth: number;
}

export const VIEWBOX_WIDTH = 480;
export const VIEWBOX_HEIGHT = 360;
export const DEFAULT_MOLECULE_HEIGHT = 360;
export const MIN_MOLECULE_HEIGHT = 200;
export const MAX_MOLECULE_HEIGHT = 720;
export const DEFAULT_MISSING_CONFORMER_TEXT = "该分子暂无可用的权威构象数据。";

const ATOM_STYLE: Record<string, { fill: string; label: string; radius: number }> = {
  C: { fill: "#334155", label: "#ffffff", radius: 10.5 },
  H: { fill: "#e2e8f0", label: "#334155", radius: 7 },
  O: { fill: "#dc2626", label: "#ffffff", radius: 10.5 },
  N: { fill: "#2563eb", label: "#ffffff", radius: 10.5 },
  S: { fill: "#d97706", label: "#ffffff", radius: 11.5 },
  P: { fill: "#ea580c", label: "#ffffff", radius: 11.5 },
  F: { fill: "#16a34a", label: "#ffffff", radius: 9.5 },
  Cl: { fill: "#16a34a", label: "#ffffff", radius: 11 },
  Br: { fill: "#7c2d12", label: "#ffffff", radius: 11.5 },
  I: { fill: "#6d28d9", label: "#ffffff", radius: 12 },
};

const DEFAULT_ATOM_STYLE = { fill: "#64748b", label: "#ffffff", radius: 10.5 };

export function isMoleculeAtom(value: unknown): value is MoleculeAtom {
  if (!value || typeof value !== "object") return false;
  const candidate = value as Record<string, unknown>;
  return (
    typeof candidate.element === "string" &&
    candidate.element.trim().length > 0 &&
    typeof candidate.x === "number" &&
    Number.isFinite(candidate.x) &&
    typeof candidate.y === "number" &&
    Number.isFinite(candidate.y) &&
    typeof candidate.z === "number" &&
    Number.isFinite(candidate.z)
  );
}

export function clampMoleculeHeight(value: number | undefined): number {
  if (typeof value !== "number" || !Number.isFinite(value)) return DEFAULT_MOLECULE_HEIGHT;
  return Math.min(MAX_MOLECULE_HEIGHT, Math.max(MIN_MOLECULE_HEIGHT, value));
}

export function projectMolecule(
  atoms: readonly MoleculeAtom[],
  yawDeg: number,
  pitchDeg: number,
  zoom: number,
  width: number = VIEWBOX_WIDTH,
  height: number = VIEWBOX_HEIGHT,
): { atoms: ProjectedAtom[]; projectBonds: (bonds: readonly MoleculeBond[]) => ProjectedBond[] } {
  const count = atoms.length;
  const meanX = count ? atoms.reduce((sum, atom) => sum + atom.x, 0) / count : 0;
  const meanY = count ? atoms.reduce((sum, atom) => sum + atom.y, 0) / count : 0;
  const meanZ = count ? atoms.reduce((sum, atom) => sum + atom.z, 0) / count : 0;
  let maxRadius = 1;
  for (const atom of atoms) {
    const dx = atom.x - meanX;
    const dy = atom.y - meanY;
    const dz = atom.z - meanZ;
    const distance = Math.sqrt(dx * dx + dy * dy + dz * dz);
    if (distance > maxRadius) maxRadius = distance;
  }
  const baseScale = (Math.min(width, height) * 0.34) / Math.max(maxRadius, 1.2);
  const scale = baseScale * zoom;
  const yaw = (yawDeg * Math.PI) / 180;
  const pitch = (pitchDeg * Math.PI) / 180;
  const cosY = Math.cos(yaw);
  const sinY = Math.sin(yaw);
  const cosP = Math.cos(pitch);
  const sinP = Math.sin(pitch);

  const projected: ProjectedAtom[] = atoms.map((atom, index) => {
    const dx = atom.x - meanX;
    const dy = atom.y - meanY;
    const dz = atom.z - meanZ;
    const rx = dx * cosY + dz * sinY;
    const rz1 = -dx * sinY + dz * cosY;
    const ry = dy * cosP - rz1 * sinP;
    const rz = dy * sinP + rz1 * cosP;
    const style = ATOM_STYLE[atom.element] ?? DEFAULT_ATOM_STYLE;
    return {
      index,
      element: atom.element,
      sourceX: atom.x,
      sourceY: atom.y,
      sourceZ: atom.z,
      cx: width / 2 + rx * scale,
      cy: height / 2 - ry * scale,
      depth: rz,
      radius: style.radius,
      color: style.fill,
      labelColor: style.label,
    };
  });

  const projectBonds = (bonds: readonly MoleculeBond[]): ProjectedBond[] => {
    const result: ProjectedBond[] = [];
    bonds.forEach((bond, bondIndex) => {
      if (
        typeof bond?.a !== "number" ||
        typeof bond?.b !== "number" ||
        !Number.isInteger(bond.a) ||
        !Number.isInteger(bond.b) ||
        bond.a < 0 ||
        bond.b < 0 ||
        bond.a >= count ||
        bond.b >= count ||
        bond.a === bond.b
      ) {
        return;
      }
      const from = projected[bond.a];
      const to = projected[bond.b];
      const order = typeof bond.order === "number" && Number.isFinite(bond.order) ? bond.order : 1;
      result.push({
        key: `bond-${bondIndex}`,
        a: bond.a,
        b: bond.b,
        x1: from.cx,
        y1: from.cy,
        x2: to.cx,
        y2: to.cy,
        order,
        aromatic: Boolean(bond.aromatic),
        depth: (from.depth + to.depth) / 2,
      });
    });
    return result.sort((left, right) => left.depth - right.depth);
  };

  return {
    atoms: [...projected].sort((left, right) => left.depth - right.depth),
    projectBonds,
  };
}
