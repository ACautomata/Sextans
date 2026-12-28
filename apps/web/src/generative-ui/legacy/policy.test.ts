import { describe, expect, it } from "vitest";
import {
  FREE_VIEW_MAX_HEIGHT,
  FREE_VIEW_MIN_HEIGHT,
  FREE_VIEW_POLICY_NAME,
  PINNED_CDN_HOSTS,
  PINNED_LIBRARY_URLS,
  applyPinnedIntegrity,
  buildFreeViewSrcDoc,
  clampFreeViewHeight,
  externalUrlsIn,
  isPinnedLibraryUrl,
  validateFreeViewHtml,
} from "./policy";

const THREE_JSDELIVR = "https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js";
const THREEDMOL_UNPKG = "https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js";

describe("free view pinned library policy", () => {
  it("pins exact library files on the four CDN hosts with SRI", () => {
    expect([...PINNED_CDN_HOSTS].sort()).toEqual(
      ["cdn.jsdelivr.net", "cdnjs.cloudflare.com", "esm.sh", "unpkg.com"].sort(),
    );
    for (const host of PINNED_CDN_HOSTS) {
      expect(PINNED_LIBRARY_URLS.some((asset) => asset.host === host)).toBe(true);
    }
    for (const asset of PINNED_LIBRARY_URLS) {
      expect(asset.url.startsWith("https://")).toBe(true);
      expect(new URL(asset.url).host).toBe(asset.host);
      expect(new URL(asset.url).search).toBe("");
      expect(new URL(asset.url).hash).toBe("");
      expect(asset.integrity).toMatch(/^sha384-[A-Za-z0-9+/]+=*$/);
    }
  });

  it("accepts only exact pinned URLs", () => {
    expect(isPinnedLibraryUrl(THREE_JSDELIVR)).toBe(true);
    expect(isPinnedLibraryUrl(THREEDMOL_UNPKG)).toBe(true);
    expect(isPinnedLibraryUrl(`${THREE_JSDELIVR}?v=1`)).toBe(false);
    expect(isPinnedLibraryUrl(`${THREE_JSDELIVR}#frag`)).toBe(false);
    expect(isPinnedLibraryUrl(`${THREE_JSDELIVR}/extra`)).toBe(false);
    expect(isPinnedLibraryUrl("https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js.evil")).toBe(false);
    expect(isPinnedLibraryUrl("https://cdn.jsdelivr.net/npm/three@0.160.0/build/other.js")).toBe(false);
    expect(isPinnedLibraryUrl("https://evil.example/three.module.js")).toBe(false);
    expect(isPinnedLibraryUrl("//cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js")).toBe(false);
    expect(isPinnedLibraryUrl("http://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js")).toBe(false);
  });

  it("finds external URLs in program text while ignoring XML namespaces", () => {
    const urls = externalUrlsIn(
      '<svg xmlns="http://www.w3.org/2000/svg"><script src="https://evil.example/x.js?a=1"></script></svg>',
    );
    expect(urls).toEqual(["https://evil.example/x.js?a=1"]);
  });

  it("rejects appended query, fragment and non-pinned URLs in free view HTML", () => {
    expect(validateFreeViewHtml(`<script src="${THREE_JSDELIVR}"></script>`).ok).toBe(true);
    for (const html of [
      `<script src="${THREE_JSDELIVR}?x=1"></script>`,
      `<script src="${THREE_JSDELIVR}#frag"></script>`,
      `<script src="${THREE_JSDELIVR}/x"></script>`,
      '<script src="https://evil.example/app.js"></script>',
      `<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.css">`,
      '<style>@import "https://unpkg.com/3dmol@2.4.2/build/other.css";</style>',
      `<script>var s = "https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js?v=1";</script>`,
      '<script src="https://cdn.jsdelivr.net/npm/three&#64;0.160.0/build/three.module.js&#63;v=1"></script>',
    ]) {
      expect(validateFreeViewHtml(html).ok, html).toBe(false);
    }
  });

  it("builds a CSP stricter than upstream with exact URLs and no connections", () => {
    const doc = buildFreeViewSrcDoc({
      html: "<p>hi</p>",
      data: { value: 1 },
      scheme: "light",
      token: "token-1",
    });
    const meta = /<meta http-equiv="Content-Security-Policy" content="([^"]+)">/.exec(doc);
    expect(meta).not.toBeNull();
    const csp = meta?.[1] ?? "";
    expect(csp).toContain("default-src 'none'");
    expect(csp).toContain("connect-src 'none'");
    expect(csp).toContain("frame-src 'none'");
    expect(csp).toContain("form-action 'none'");
    expect(csp).toContain("base-uri 'none'");
    expect(csp).toContain(`trusted-types ${FREE_VIEW_POLICY_NAME}`);
    expect(csp).toContain("require-trusted-types-for 'script'");
    for (const asset of PINNED_LIBRARY_URLS) {
      expect(csp).toContain(asset.url);
    }
    expect(csp).not.toContain("https://cdn.jsdelivr.net ");
    expect(csp).not.toContain("fonts.googleapis.com");
    expect(csp).not.toContain("img-src https:");
    expect(doc.indexOf("Content-Security-Policy")).toBeLessThan(doc.indexOf("__SEXTANS_DATA__"));
  });

  it("injects escaped data before the model HTML and clamps heights", () => {
    const doc = buildFreeViewSrcDoc({
      html: "<p>model</p>",
      data: { smi: "</script><script>alert(1)</script>", n: 2 },
      scheme: "light",
      token: "token-1",
    });
    expect(doc).toContain("window.__SEXTANS_DATA__=");
    expect(doc).toContain("\\u003c/script>");
    expect(doc.indexOf("window.__SEXTANS_DATA__")).toBeLessThan(doc.indexOf("<p>model</p>"));
    expect(doc).toContain("token-1");
    expect(clampFreeViewHeight(undefined)).toBeNull();
    expect(clampFreeViewHeight(10)).toBe(FREE_VIEW_MIN_HEIGHT);
    expect(clampFreeViewHeight(300)).toBe(300);
    expect(clampFreeViewHeight(99999)).toBe(FREE_VIEW_MAX_HEIGHT);
  });

  it("adds pinned SRI integrity and crossorigin to external script and style tags", () => {
    const html = applyPinnedIntegrity(
      `<script src="${THREE_JSDELIVR}"></script><link rel="stylesheet" href="${THREEDMOL_UNPKG}">`,
    );
    expect(html).toContain('integrity="sha384-61S/Nu32S3E5+n+KpCOTb2eRYps6fVKm+9Gz1QBvSePFthb46f063Aa/qe/lykFZ"');
    expect(html).toContain('crossorigin="anonymous"');
  });

  it("leaves ES module imports of pinned URLs without SRI because only literal tags are rewritten", () => {
    const moduleUrl = "https://esm.sh/three@0.160.0/es2022/three.mjs";
    expect(isPinnedLibraryUrl(moduleUrl)).toBe(true);
    const html = `<script type="module">import * as THREE from "${moduleUrl}";</script>`;
    const rewritten = applyPinnedIntegrity(html);
    expect(rewritten).toBe(html);
    expect(rewritten).not.toContain("integrity=");
  });
});

