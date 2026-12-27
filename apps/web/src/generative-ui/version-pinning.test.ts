import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  INTERFACE_SCHEMA_VERSION,
  LANG_CORE_VERSION,
  LIBRARY_NAME,
  LIBRARY_VERSION,
  OPENUI_SPEC_SCHEMA_VERSION,
  OPENUI_WHITELIST_SCHEMA_VERSION,
  REACT_LANG_VERSION,
} from "./library";
import { PROMPT_VERSION } from "./prompt";

const REPO_ROOT = resolve(process.cwd(), "../..");

function repoFile(path: string): string {
  return readFileSync(resolve(REPO_ROOT, path), "utf-8");
}

type LockEntry = { specifier: string; version: string };

function lockEntry(importer: string, name: string): LockEntry {
  const lock = repoFile("pnpm-lock.yaml");
  const start = lock.indexOf(`\n  ${importer}:`);
  if (start < 0) throw new Error(`importer ${importer} not found in pnpm-lock.yaml`);
  const rest = lock.slice(start + 1);
  const end = rest.search(/\n {2}\S/);
  const block = end >= 0 ? rest.slice(0, end) : rest;
  const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const pattern = new RegExp(
    `^      '?${escaped}'?:\\n        specifier: (.+)\\n        version: (.+)$`,
    "m",
  );
  const match = block.match(pattern);
  if (!match) throw new Error(`${name} not found in importer ${importer}`);
  return { specifier: match[1].trim(), version: match[2].trim() };
}

function pythonConstant(name: string): string {
  const source = repoFile("packages/contracts/src/sextans/contracts/generative_ui.py");
  const match = source.match(new RegExp(`^${name}\\s*=\\s*"([^"]+)"`, "m"));
  if (!match) throw new Error(`constant ${name} not found in contracts`);
  return match[1];
}

describe("OpenUI version pinning", () => {
  const webPackage = JSON.parse(repoFile("apps/web/package.json")) as {
    dependencies: Record<string, string>;
  };

  it("pins every OpenUI package and zod to an exact version", () => {
    const exact = /^\d+\.\d+\.\d+$/;
    for (const name of [
      "@openuidev/intelligent-ui-library",
      "@openuidev/lang-core",
      "@openuidev/react-lang",
      "zod",
    ]) {
      const version = webPackage.dependencies[name];
      expect(version, `${name} must be exact (use --save-exact)`).toMatch(exact);
    }
    expect(webPackage.dependencies["@openuidev/intelligent-ui-library"]).toBe("0.0.7");
    expect(webPackage.dependencies["@openuidev/react-lang"]).toBe("1.4.2");
    expect(webPackage.dependencies["@openuidev/lang-core"]).toBe("1.4.2");
  });

  it("keeps the lockfile importers on the same exact versions", () => {
    for (const name of [
      "@openuidev/intelligent-ui-library",
      "@openuidev/lang-core",
      "@openuidev/react-lang",
      "zod",
    ]) {
      const pinned = webPackage.dependencies[name];
      const entry = lockEntry("apps/web", name);
      expect(entry.specifier, `${name} lockfile specifier`).toBe(pinned);
      expect(
        entry.version === pinned || entry.version.startsWith(`${pinned}(`),
        `${name} resolved version`,
      ).toBe(true);
    }
  });

  it("binds adapter constants to package.json and Python contracts", () => {
    expect(LIBRARY_NAME).toBe("@openuidev/intelligent-ui-library");
    expect(LIBRARY_VERSION).toBe(webPackage.dependencies["@openuidev/intelligent-ui-library"]);
    expect(REACT_LANG_VERSION).toBe(webPackage.dependencies["@openuidev/react-lang"]);
    expect(LANG_CORE_VERSION).toBe(webPackage.dependencies["@openuidev/lang-core"]);
    expect(pythonConstant("INTERFACE_LIBRARY")).toBe(LIBRARY_NAME);
    expect(pythonConstant("INTERFACE_LIBRARY_VERSION")).toBe(LIBRARY_VERSION);
    expect(pythonConstant("INTERFACE_SCHEMA_VERSION")).toBe(INTERFACE_SCHEMA_VERSION);
  });

  it("binds committed spec, whitelist and prompt to the adapter versions", () => {
    const spec = JSON.parse(
      repoFile("apps/web/src/generative-ui/generated/openui-spec.json"),
    ) as Record<string, unknown>;
    const whitelist = JSON.parse(
      repoFile("services/agent-runtime/runtime/app/presentation/generated/openui-library.json"),
    ) as Record<string, unknown>;
    const prompt = repoFile("apps/web/src/generative-ui/generated/system-prompt.zh.txt");
    const runtimePrompt = repoFile(
      "services/agent-runtime/runtime/app/presentation/generated/system-prompt.zh.txt",
    );

    expect(spec.schema_version).toBe(OPENUI_SPEC_SCHEMA_VERSION);
    expect(whitelist.schema_version).toBe(OPENUI_WHITELIST_SCHEMA_VERSION);
    for (const artifact of [spec, whitelist]) {
      expect(artifact.library).toBe(LIBRARY_NAME);
      expect(artifact.library_version).toBe(LIBRARY_VERSION);
      expect(artifact.react_lang_version).toBe(REACT_LANG_VERSION);
      expect(artifact.lang_core_version).toBe(LANG_CORE_VERSION);
      expect(artifact.prompt_version).toBe(PROMPT_VERSION);
      expect(artifact.prompt_sha256).toBe(spec.prompt_sha256);
      expect(artifact.spec_sha256).toBe(spec.spec_sha256);
    }
    expect(prompt).toBe(runtimePrompt);
    expect(spec.prompt_sha256).toMatch(/^[0-9a-f]{64}$/);
    expect(spec.spec_sha256).toMatch(/^[0-9a-f]{64}$/);
    expect(whitelist.prompt_version).toBe(spec.prompt_version);
  });

  it("documents that SRI covers only literal script and link tags", () => {
    const files = [
      repoFile("deploy/README.md"),
      repoFile("docs/agents/generative-ui.md"),
    ];
    for (const text of files) {
      expect(text).toContain("字面");
      expect(text).toContain("ES module");
      expect(text).toMatch(/不带 SRI|无 SRI/);
    }
  });
});
