// Controlled 3D molecular view registered through the OpenUI adapter library.
// Renders authoritative conformation coordinates (atoms/bonds transcribed from
// MCP query results) with purely local read-only rotate/zoom interactions.
// Never uses dataRef, host data bridges, iframes, external scripts or CDNs, and
// never fabricates schematic geometry when conformation data is absent.
import { createElement, useMemo, useState } from "react";
import { defineComponent } from "@openuidev/react-lang";
import { z } from "zod/v4";
import {
  DEFAULT_MISSING_CONFORMER_TEXT,
  VIEWBOX_HEIGHT,
  VIEWBOX_WIDTH,
  clampMoleculeHeight,
  isMoleculeAtom,
  projectMolecule,
  type MoleculeAtom,
  type MoleculeBond,
} from "./molecule3d-projection";

export const MOLECULE3D_COMPONENT = "Molecule3D";

export const MoleculeAtomSchema = z.object({
  element: z.string().min(1),
  x: z.number(),
  y: z.number(),
  z: z.number(),
});

export const MoleculeBondSchema = z.object({
  a: z.number(),
  b: z.number(),
  order: z.number(),
  aromatic: z.boolean().optional(),
});

export const Molecule3DSchema = z.object({
  atoms: z.array(MoleculeAtomSchema).optional(),
  bonds: z.array(MoleculeBondSchema).optional(),
  title: z.string().optional(),
  height: z.number().optional(),
  message: z.string().optional(),
});

export const MOLECULE3D_DESCRIPTION =
  "受控三维分子视图：参数 atoms 为原子构象数组（每项含 element、x、y、z，坐标单位埃，取自来源查询记录 conformer.atoms），bonds 为化学键数组（每项含 a、b、order、可选 aromatic，取自 conformer.bonds），title 为可选中文标题或分子式，height 为可选视图高度（200 到 720 像素），message 为可选中文说明。atoms 与 bonds 必须从 include_conformer=true 的物性计算结果逐字转写，并在 descriptor.source_tool_call_ids 标注来源查询记录；不得改写、四舍五入、由结构文本推导或使用示意几何。组件只做本地只读旋转、缩放与重置视角，不使用 dataRef、不读取宿主注入数据、不发起网络请求。当查询记录没有构象或带 conformer_error 时，atoms 传空数组并在 message 填入 conformer_error.message 或中文原因说明；此时组件只显示中文说明，不绘制任何分子几何。";

interface Molecule3DViewState {
  yaw: number;
  pitch: number;
  zoom: number;
}

const INITIAL_VIEW: Molecule3DViewState = { yaw: 0, pitch: 0, zoom: 1 };

const CONTROL_BUTTON_STYLE = {
  fontSize: "12px",
  padding: "3px 10px",
  borderRadius: "6px",
  border: "1px solid #cbd5e1",
  background: "#ffffff",
  color: "#1e293b",
  cursor: "pointer",
} as const;

function Molecule3DRenderer({
  props,
}: {
  props: z.infer<typeof Molecule3DSchema>;
}) {
  const [view, setView] = useState<Molecule3DViewState>(INITIAL_VIEW);
  const atoms = useMemo<MoleculeAtom[]>(
    () => (Array.isArray(props.atoms) ? props.atoms.filter(isMoleculeAtom) : []),
    [props.atoms],
  );
  const bonds = useMemo<MoleculeBond[]>(
    () => (Array.isArray(props.bonds) ? props.bonds : []),
    [props.bonds],
  );
  const height = clampMoleculeHeight(props.height);

  if (atoms.length === 0) {
    const text = props.message?.trim() || DEFAULT_MISSING_CONFORMER_TEXT;
    return createElement(
      "div",
      {
        className: "molecule3d-empty",
        "data-molecule3d": "empty",
        role: "note",
        "aria-label": props.title || "三维分子视图",
      },
      createElement("p", { style: { margin: 0, color: "#334155" } }, text),
    );
  }

  const projected = projectMolecule(atoms, view.yaw, view.pitch, view.zoom);
  const projectedBonds = projected.projectBonds(bonds);
  const ariaLabel = props.title?.trim()
    ? `${props.title.trim()}三维分子视图`
    : "三维分子视图";
  const summary = `${props.title?.trim() ? `${props.title.trim()}：` : ""}${atoms.length} 个原子，${projectedBonds.length} 个化学键（坐标单位：埃）`;

  const rotateBy = (deltaYaw: number, deltaPitch: number) => {
    setView((current) => ({
      ...current,
      yaw: current.yaw + deltaYaw,
      pitch: current.pitch + deltaPitch,
    }));
  };
  const zoomBy = (factor: number) => {
    setView((current) => ({
      ...current,
      zoom: Math.min(4, Math.max(0.3, Number((current.zoom * factor).toFixed(4)))),
    }));
  };

  return createElement(
    "div",
    {
      className: "molecule3d",
      "data-molecule3d": "root",
      "data-yaw": view.yaw,
      "data-pitch": view.pitch,
      "data-zoom": view.zoom,
      "data-atom-count": atoms.length,
      "data-bond-count": projectedBonds.length,
      role: "group",
      "aria-label": ariaLabel,
    },
    props.title?.trim()
      ? createElement(
          "p",
          { style: { margin: "0 0 4px", fontWeight: 600, color: "#0f172a" } },
          props.title.trim(),
        )
      : null,
    createElement(
      "div",
      {
        "data-molecule3d-toolbar": "controls",
        "aria-label": "三维视图操作",
        style: { display: "flex", flexWrap: "wrap", gap: "6px", marginBottom: "8px" },
      },
      createElement(
        "button",
        {
          type: "button",
          style: CONTROL_BUTTON_STYLE,
          onClick: () => rotateBy(-20, 0),
        },
        "向左旋转",
      ),
      createElement(
        "button",
        {
          type: "button",
          style: CONTROL_BUTTON_STYLE,
          onClick: () => rotateBy(20, 0),
        },
        "向右旋转",
      ),
      createElement(
        "button",
        {
          type: "button",
          style: CONTROL_BUTTON_STYLE,
          onClick: () => rotateBy(0, -15),
        },
        "向上旋转",
      ),
      createElement(
        "button",
        {
          type: "button",
          style: CONTROL_BUTTON_STYLE,
          onClick: () => rotateBy(0, 15),
        },
        "向下旋转",
      ),
      createElement(
        "button",
        { type: "button", style: CONTROL_BUTTON_STYLE, onClick: () => zoomBy(1.25) },
        "放大",
      ),
      createElement(
        "button",
        { type: "button", style: CONTROL_BUTTON_STYLE, onClick: () => zoomBy(0.8) },
        "缩小",
      ),
      createElement(
        "button",
        {
          type: "button",
          style: CONTROL_BUTTON_STYLE,
          onClick: () => setView(INITIAL_VIEW),
        },
        "重置视角",
      ),
    ),
    createElement(
      "svg",
      {
        "data-molecule3d": "viewport",
        viewBox: `0 0 ${VIEWBOX_WIDTH} ${VIEWBOX_HEIGHT}`,
        width: "100%",
        style: {
          height: `${height}px`,
          display: "block",
          background: "#f8fafc",
          borderRadius: "8px",
          border: "1px solid #e2e8f0",
        },
        role: "img",
        "aria-label": ariaLabel,
      },
      createElement(
        "g",
        { "data-molecule3d-bonds": "layer" },
        projectedBonds.map((bond) =>
          createElement("line", {
            key: bond.key,
            "data-molecule3d-bond": `${bond.a}-${bond.b}`,
            "data-bond-order": bond.order,
            x1: bond.x1,
            y1: bond.y1,
            x2: bond.x2,
            y2: bond.y2,
            stroke: "#64748b",
            strokeWidth: bond.order >= 1.5 ? 3.5 : 2.5,
            strokeDasharray: bond.aromatic ? "4 2" : undefined,
            strokeLinecap: "round",
          }),
        ),
      ),
      createElement(
        "g",
        { "data-molecule3d-atoms": "layer" },
        projected.atoms.map((atom) =>
          createElement(
            "g",
            {
              key: atom.index,
              "data-molecule3d-atom": atom.index,
              "data-element": atom.element,
              "data-x": atom.sourceX,
              "data-y": atom.sourceY,
              "data-z": atom.sourceZ,
            },
            createElement("circle", {
              cx: atom.cx,
              cy: atom.cy,
              r: atom.radius,
              fill: atom.color,
              stroke: "rgba(15, 23, 42, 0.3)",
              strokeWidth: 1,
            }),
            createElement(
              "text",
              {
                x: atom.cx,
                y: atom.cy,
                fontSize: 9,
                fontWeight: 600,
                textAnchor: "middle",
                dominantBaseline: "central",
                fill: atom.labelColor,
                pointerEvents: "none",
              },
              atom.element,
            ),
          ),
        ),
      ),
    ),
    createElement(
      "p",
      { "data-molecule3d-summary": "summary", style: { margin: "6px 0 0", fontSize: "12px", color: "#475569" } },
      summary,
    ),
  );
}

export const Molecule3DComponent = defineComponent({
  name: MOLECULE3D_COMPONENT,
  props: Molecule3DSchema,
  description: MOLECULE3D_DESCRIPTION,
  component: Molecule3DRenderer,
});
