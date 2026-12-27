import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  DEVTOOLS_ALLOWED_GUARD_SYMBOL,
  findDevtoolsViolations,
  locateGuardSymbol,
  scanBuildReport,
  type BuildArtifact,
} from "./build-guard";

const REPO_ROOT = resolve(process.cwd(), "../..");

function repoFile(path: string): string {
  return readFileSync(resolve(REPO_ROOT, path), "utf-8");
}

describe("OpenUI telemetry and devtools guards", () => {
  it("blocks dependency install scripts so install telemetry cannot run", () => {
    const root = JSON.parse(repoFile("package.json")) as {
      pnpm?: { onlyBuiltDependencies?: string[] };
    };
    expect(root.pnpm?.onlyBuiltDependencies).toEqual([]);
  });

  it("sets telemetry-off env on every Node entry point for OpenUI", () => {
    const web = JSON.parse(repoFile("apps/web/package.json")) as {
      scripts: Record<string, string>;
    };
    for (const script of [
      "dev",
      "build",
      "test",
      "typecheck",
      "e2e",
      "generate:openui",
      "generate:openui:check",
      "verify:openui-build",
    ]) {
      expect(web.scripts[script], `apps/web script ${script}`).toContain(
        "OPENUI_TELEMETRY_DISABLED=1",
      );
      expect(web.scripts[script], `apps/web script ${script}`).toContain(
        "DO_NOT_TRACK=1",
      );
    }
    for (const line of [
      "openui:",
      "openui-check:",
      "openui-build-check:",
      "openui-build-verify:",
    ]) {
      const target = repoFile("Makefile").split("\n").join("\n");
      const match = target.match(new RegExp(`^${line}\\n(.*)$`, "m"));
      expect(match?.[1], `Makefile ${line}`).toContain("OPENUI_TELEMETRY_DISABLED=1");
      expect(match?.[1], `Makefile ${line}`).toContain("DO_NOT_TRACK=1");
    }
    expect(repoFile("apps/web/Dockerfile")).toContain(
      "ENV OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1",
    );
    const ci = repoFile(".github/workflows/ci.yml");
    expect(ci).toContain("OPENUI_TELEMETRY_DISABLED");
    expect(ci).toContain("DO_NOT_TRACK");
    expect(ci).toContain("make openui-check");
    expect(ci).toContain("make openui-build-verify");
    expect(ci).toContain("pnpm build");
  });

  it("installs the devtools guard before react-lang can evaluate", () => {
    const main = repoFile("apps/web/src/main.tsx");
    const library = repoFile("apps/web/src/generative-ui/library.tsx");
    const guard = repoFile("apps/web/src/generative-ui/devtools-guard.ts");
    expect(main.indexOf('import "./generative-ui/devtools-guard"')).toBe(0);
    expect(library.indexOf('import "./devtools-guard"')).toBeLessThan(
      library.indexOf('from "@openuidev/react-lang"'),
    );
    expect(guard).toContain(DEVTOOLS_ALLOWED_GUARD_SYMBOL);
  });

  it("sets the devtools auto-mount guard flag when the guard module loads", async () => {
    await import("./devtools-guard");
    const flags = globalThis as unknown as Record<symbol, unknown>;
    expect(flags[Symbol.for(DEVTOOLS_ALLOWED_GUARD_SYMBOL)]).toBe(true);
  });

  it("flags devtools bootstrap leaks in production artifacts and allows the guard symbol", () => {
    const clean: BuildArtifact[] = [
      { path: "index.html", content: '<script type="module" src="/assets/index-abc.js"></script>' },
      {
        path: "assets/index-abc.js",
        content: `Symbol.for("${DEVTOOLS_ALLOWED_GUARD_SYMBOL}")`,
      },
    ];
    expect(findDevtoolsViolations(clean)).toEqual([]);
    expect(locateGuardSymbol(clean)).toEqual(["assets/index-abc.js"]);
    expect(scanBuildReport(clean)).toMatchObject({ violations: [] });

    const leaked: BuildArtifact[] = [
      {
        path: "assets/index-abc.js",
        content: 'import("@openuidev/devtools");div.setAttribute("data-openui-devtools-auto-mount","");OpenUIDevtools;__autoMounted;',
      },
    ];
    expect(findDevtoolsViolations(leaked)).toEqual([
      "assets/index-abc.js: contains @openuidev/devtools",
      "assets/index-abc.js: contains data-openui-devtools",
      "assets/index-abc.js: contains OpenUIDevtools",
      "assets/index-abc.js: contains __autoMounted",
    ]);
  });

  it("reports missing or malformed build entry artifacts", () => {
    expect(scanBuildReport([]).violations).toEqual([
      "index.html is missing",
      "no built JavaScript assets found",
      "no entry index-*.js asset found",
    ]);
    expect(
      scanBuildReport([
        { path: "index.html", content: "<html></html>" },
        { path: "assets/main.js", content: "console.log(1)" },
      ]).violations,
    ).toEqual([
      "index.html does not reference a built module script",
      "no entry index-*.js asset found",
    ]);
  });
});
