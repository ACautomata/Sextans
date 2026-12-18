import { describe, expect, it } from "vitest";
import styles from "./styles.css?raw";
import workbench from "./workbench.css?raw";

const combined = `${styles}\n${workbench}`;

describe("print-inspired editorial visual system", () => {
  it("uses the LISHEN blue/red palette", () => {
    expect(combined).toContain("--blue: #1d4f9f");
    expect(combined).toContain("--blue-deep: #143a78");
    expect(combined).toContain("--blue-wash: #e8eef8");
    expect(combined).toContain("--red: #c8202f");
    expect(combined).toContain("--red-wash: #f9e6e8");
  });

  it("uses paper background, serif body at 17px, small labels and 20px headings", () => {
    expect(combined).toContain("--paper: #f5f3ed");
    expect(combined).toMatch(/body\s*\{[^}]*font-family:\s*var\(--serif\)/);
    expect(combined).toMatch(/body\s*\{[^}]*font-size:\s*17px/);
    expect(combined).toContain("font-size: 11.5px");
    expect(combined).toContain("font-size: 12px");
    expect(combined).toContain("font-size: 20px");
  });

  it("lays out the three-column workbench at 280px / fluid / 320px", () => {
    expect(workbench).toContain("grid-template-columns: 280px minmax(0, 1fr) 320px");
  });

  it("uses thin rules, a double-line header and no rounded corners", () => {
    expect(workbench).toContain("border-bottom: 3px double");
    expect(workbench).toContain("border-right: 1px solid");
    expect(workbench).toContain("border-left: 1px solid");
    const radii = [...combined.matchAll(/border-radius:\s*([^;]+);/g)].map((match) =>
      match[1].trim(),
    );
    expect(radii.length).toBeGreaterThan(0);
    expect(radii.every((radius) => radius === "0" || radius === "0px")).toBe(true);
  });
});
