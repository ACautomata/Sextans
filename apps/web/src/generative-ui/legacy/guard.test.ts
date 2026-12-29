import { describe, expect, it } from "vitest";
import { FREE_VIEW_GUARD_SCRIPT_ID, buildFreeViewGuardScript } from "./policy";

describe("free view guard script", () => {
  it("removes its own script node so the continue-asking token is not readable from the DOM", () => {
    const token = "per-mount-secret-token";
    const script = document.createElement("script");
    script.id = FREE_VIEW_GUARD_SCRIPT_ID;
    script.textContent = buildFreeViewGuardScript(token);
    document.head.appendChild(script);

    expect(document.getElementById(FREE_VIEW_GUARD_SCRIPT_ID)).toBeNull();
    const scriptText = Array.from(document.querySelectorAll("script"))
      .map((node) => node.textContent ?? "")
      .join("\n");
    expect(scriptText).not.toContain(token);
    expect(scriptText).not.toContain("var TOKEN=");
  });
});
