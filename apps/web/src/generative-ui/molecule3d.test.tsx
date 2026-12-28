import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { InterfaceDescriptor } from "@sextans/api-client";
import { GeneratedInterface } from "./GeneratedInterface";
import { unavailableFreeViewDataResolver } from "./free-view/data";
import { generativeLibrary } from "./library";
import { validateProgram } from "./validate";
import type { GeneratedInterfaceRecord } from "./types";

const ATOMS = [
  { element: "C", x: -0.8595, y: 0.0479, z: -0.277 },
  { element: "O", x: 1.539, y: -0.1075, z: -0.3412 },
  { element: "H", x: -1.7188, y: 0.3208, z: 0.3417 },
];
const BONDS = [
  { a: 0, b: 1, order: 1.0, aromatic: false },
  { a: 0, b: 2, order: 1.0 },
];

function recordFor(program: string, overrides: Partial<GeneratedInterfaceRecord> = {}): GeneratedInterfaceRecord {
  const descriptor: InterfaceDescriptor = {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program,
    source_tool_call_ids: ["call-props-1"],
  };
  return {
    interfaceId: "iface-3d-1",
    toolCallId: "call-iface-3d-1",
    descriptor,
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    rule: "presentation_rules",
    code: null,
    ...overrides,
  };
}

function moleculeProgram(atoms: unknown = ATOMS, bonds: unknown = BONDS, extra = ""): string {
  const arg3 = extra || '"甲醇（CH4O）三维构象", 360';
  return `root = Col([view])\nview = Molecule3D(${JSON.stringify(atoms)}, ${JSON.stringify(bonds)}, ${arg3})`;
}

afterEach(() => {
  cleanup();
});

describe("Molecule3D controlled component", () => {
  it("is registered in the adapter catalog and parses atom/bond parameters", () => {
    expect(Object.keys(generativeLibrary.components)).toContain("Molecule3D");
    expect(generativeLibrary.components.Molecule3D.description).toMatch(/[\u4e00-\u9fff]/);
    const result = validateProgram(moleculeProgram());
    expect(result.ok).toBe(true);
  });

  it("renders authoritative atoms and bonds in an inline SVG without iframes or host data", () => {
    const { container } = render(<GeneratedInterface record={recordFor(moleculeProgram())} />);
    expect(container.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
    const root = container.querySelector('[data-molecule3d="root"]');
    expect(root).not.toBeNull();
    expect(root?.getAttribute("data-atom-count")).toBe("3");
    expect(root?.getAttribute("data-bond-count")).toBe("2");
    const atoms = container.querySelectorAll("[data-molecule3d-atom]");
    expect(atoms).toHaveLength(3);
    const first = container.querySelector('[data-molecule3d-atom="0"]') as HTMLElement;
    expect(first.getAttribute("data-element")).toBe("C");
    expect(Number(first.getAttribute("data-x"))).toBeCloseTo(-0.8595, 6);
    expect(Number(first.getAttribute("data-y"))).toBeCloseTo(0.0479, 6);
    expect(Number(first.getAttribute("data-z"))).toBeCloseTo(-0.277, 6);
    expect(container.querySelectorAll("[data-molecule3d-bond]")).toHaveLength(2);
    expect(container.querySelector("iframe")).toBeNull();
    expect(container.innerHTML).not.toContain("__SEXTANS_DATA__");
    expect(container.innerHTML).not.toContain("https://");
    cleanup();
    const resolver = vi.fn(unavailableFreeViewDataResolver);
    render(<GeneratedInterface record={recordFor(moleculeProgram())} resolveFreeViewData={resolver} />);
    expect(resolver).not.toHaveBeenCalled();
  });

  it("supports read-only local rotate, zoom and reset interactions deterministically", () => {
    const { container, rerender } = render(<GeneratedInterface record={recordFor(moleculeProgram())} />);
    const root = () => container.querySelector('[data-molecule3d="root"]') as HTMLElement;
    const firstAtomCx = () =>
      Number(
        container
          .querySelector('[data-molecule3d-atom="0"] circle')
          ?.getAttribute("cx") ?? "0",
      );
    expect(root().getAttribute("data-yaw")).toBe("0");
    expect(root().getAttribute("data-zoom")).toBe("1");
    const initialCx = firstAtomCx();

    fireEvent.click(screen.getByRole("button", { name: "向右旋转" }));
    expect(Number(root().getAttribute("data-yaw"))).not.toBe(0);
    expect(firstAtomCx()).not.toBeCloseTo(initialCx, 4);

    fireEvent.click(screen.getByRole("button", { name: "放大" }));
    expect(Number(root().getAttribute("data-zoom"))).toBeGreaterThan(1);

    fireEvent.click(screen.getByRole("button", { name: "重置视角" }));
    expect(root().getAttribute("data-yaw")).toBe("0");
    expect(root().getAttribute("data-pitch")).toBe("0");
    expect(root().getAttribute("data-zoom")).toBe("1");
    expect(firstAtomCx()).toBeCloseTo(initialCx, 6);

    // Fresh mount (replay/refresh) renders the exact same initial projection.
    const fresh = render(<GeneratedInterface record={recordFor(moleculeProgram())} />);
    const freshCx = Number(
      fresh.container.querySelector('[data-molecule3d-atom="0"] circle')?.getAttribute("cx") ?? "0",
    );
    expect(freshCx).toBeCloseTo(initialCx, 6);
    fresh.unmount();
    rerender(<GeneratedInterface record={recordFor(moleculeProgram())} />);
  });

  it("shows Chinese explanation without any schematic geometry when conformation is missing", () => {
    const { container, unmount } = render(
      <GeneratedInterface
        record={recordFor(
          moleculeProgram([], [], '"乙醇", 360, "无法生成分子构象，请稍后重试"'),
        )}
      />,
    );
    expect(container.querySelector('[data-molecule3d="empty"]')).not.toBeNull();
    expect(screen.getByText("无法生成分子构象，请稍后重试")).toBeVisible();
    expect(container.querySelectorAll("[data-molecule3d-atom]")).toHaveLength(0);
    expect(container.querySelectorAll("circle")).toHaveLength(0);
    expect(container.querySelectorAll("polygon, polyline, path")).toHaveLength(0);
    expect(screen.queryByRole("alert")).toBeNull();
    unmount();

    const fallback = render(
      <GeneratedInterface record={recordFor("root = Col([view])\nview = Molecule3D()")} />,
    );
    expect(fallback.container.querySelector('[data-molecule3d="empty"]')).not.toBeNull();
    expect(fallback.container.textContent).toContain("暂无可用的权威构象数据");
    expect(fallback.container.querySelectorAll("[data-molecule3d-atom]")).toHaveLength(0);
  });

  it("rejects invalid atom coordinates at validation and falls back to plain text", () => {
    const badProgram =
      'root = Col([view])\nview = Molecule3D([{element: "C", x: "错误", y: 0, z: 0}], [])';
    expect(validateProgram(badProgram).ok).toBe(false);
    const { container } = render(<GeneratedInterface record={recordFor(badProgram)} />);
    expect(container.querySelector('[data-generated-interface="fallback"]')).not.toBeNull();
    expect(container.querySelectorAll("[data-molecule3d-atom]")).toHaveLength(0);
  });
});
