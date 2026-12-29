import { act, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { HardenedHtmlView } from "./HtmlView";
import { FREE_VIEW_PLACEHOLDER } from "./policy";
import { normalizeDataRef } from "./data";

describe("HardenedHtmlView", () => {
  it("keeps the official iframe sandbox constraints and Chinese copy", () => {
    const { container } = render(
      <HardenedHtmlView html="<p>自由视图内容</p>" pending={false} data={{ ok: true }} />,
    );
    const frame = container.querySelector("iframe");
    expect(frame).not.toBeNull();
    expect(frame?.getAttribute("sandbox")).toBe("allow-scripts");
    expect(frame?.getAttribute("sandbox")).not.toContain("allow-same-origin");
    expect(frame?.getAttribute("referrerpolicy")).toBe("no-referrer");
    expect(frame?.getAttribute("title")).toBe("自由视图");
    const srcDoc = frame?.getAttribute("srcdoc") ?? "";
    expect(srcDoc).toContain("default-src 'none'");
    expect(srcDoc).toContain("connect-src 'none'");
    expect(srcDoc).toContain("trusted-types sextans-free-view");
    expect(srcDoc).toContain("window.__SEXTANS_DATA__=");
    expect(srcDoc).toContain("<p>自由视图内容</p>");
  });

  it("shows the Chinese placeholder while pending and mounts no iframe", () => {
    const { container } = render(
      <HardenedHtmlView html="<p>x</p>" pending data={null} />,
    );
    expect(screen.getByText(FREE_VIEW_PLACEHOLDER)).toBeVisible();
    expect(container.querySelector("iframe")).toBeNull();
  });

  it("clamps fixed heights to 80–2400 and defaults to 360 when auto", () => {
    const { container, rerender } = render(
      <HardenedHtmlView html="<p>x</p>" height={10} pending={false} data={null} />,
    );
    const root = () => container.querySelector('[data-free-view="root"]') as HTMLElement;
    expect(root().style.height).toBe("80px");
    rerender(<HardenedHtmlView html="<p>x</p>" height={99999} pending={false} data={null} />);
    expect(root().style.height).toBe("2400px");
    rerender(<HardenedHtmlView html="<p>x</p>" height={400} pending={false} data={null} />);
    expect(root().style.height).toBe("400px");
    rerender(<HardenedHtmlView html="<p>x</p>" pending={false} data={null} />);
    expect(root().style.height).toBe("360px");
  });

  it("accepts height messages only from its own iframe", () => {
    const { container } = render(
      <HardenedHtmlView html="<p>x</p>" pending={false} data={null} />,
    );
    const frame = container.querySelector("iframe") as HTMLIFrameElement;
    const root = container.querySelector('[data-free-view="root"]') as HTMLElement;
    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          source: window,
          data: { type: "sextans-free-view-height", height: 1000 },
        }),
      );
    });
    expect(root.style.height).toBe("360px");
    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          source: frame.contentWindow,
          data: { type: "sextans-free-view-height", height: 1000 },
        }),
      );
    });
    expect(root.style.height).toBe("1002px");
  });

  it("normalizes data references for the resolver contract reserved for #153", () => {
    expect(normalizeDataRef("query_record:q1")).toEqual(["query_record:q1"]);
    expect(normalizeDataRef([" artifact:a1 ", "artifact:a1", "hot_note:n1"])).toEqual([
      "artifact:a1",
      "hot_note:n1",
    ]);
    expect(normalizeDataRef("")).toBeNull();
    expect(normalizeDataRef([])).toBeNull();
    expect(normalizeDataRef([""])).toBeNull();
    expect(normalizeDataRef(42)).toBeNull();
  });
});
