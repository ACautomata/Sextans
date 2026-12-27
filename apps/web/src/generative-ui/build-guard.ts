// Pure scanning rules for the production build verification. The production
// bundle must not contain the OpenUI devtools bootstrap; only our own guard
// symbol (set before @openuidev/react-lang is imported) is allowed to mention
// the devtools symbol namespace.

export const DEVTOOLS_FORBIDDEN_MARKERS = [
  "@openuidev/devtools",
  "data-openui-devtools",
  "OpenUIDevtools",
  "__autoMounted",
  "devtools.browser",
] as const;

export const DEVTOOLS_ALLOWED_GUARD_SYMBOL = "openui.devtools.autoMount";

export interface BuildArtifact {
  path: string;
  content: string;
}

export interface BuildScanReport {
  violations: string[];
  largestChunks: Array<{ path: string; bytes: number }>;
}

export function findDevtoolsViolations(artifacts: BuildArtifact[]): string[] {
  const violations: string[] = [];
  for (const artifact of artifacts) {
    for (const marker of DEVTOOLS_FORBIDDEN_MARKERS) {
      if (artifact.content.includes(marker)) {
        violations.push(`${artifact.path}: contains ${marker}`);
      }
    }
  }
  return violations;
}

export function locateGuardSymbol(artifacts: BuildArtifact[]): string[] {
  return artifacts
    .filter((artifact) => artifact.content.includes(DEVTOOLS_ALLOWED_GUARD_SYMBOL))
    .map((artifact) => artifact.path);
}

export function summarizeLargestChunks(
  artifacts: BuildArtifact[],
  limit = 10,
): Array<{ path: string; bytes: number }> {
  return [...artifacts]
    .map((artifact) => ({
      path: artifact.path,
      bytes: new TextEncoder().encode(artifact.content).length,
    }))
    .sort((left, right) => right.bytes - left.bytes)
    .slice(0, limit);
}

export function checkEntryArtifacts(artifacts: BuildArtifact[]): string[] {
  const problems: string[] = [];
  const html = artifacts.find((artifact) => artifact.path === "index.html");
  if (!html) {
    problems.push("index.html is missing");
  } else if (!/<script[^>]+type=["']module["'][^>]+src=["'][^"']+\.js["']/.test(html.content)) {
    problems.push("index.html does not reference a built module script");
  }
  const jsAssets = artifacts.filter(
    (artifact) => artifact.path.startsWith("assets/") && artifact.path.endsWith(".js"),
  );
  if (jsAssets.length === 0) {
    problems.push("no built JavaScript assets found");
  }
  const mainAsset = jsAssets.find((artifact) => /index-.*\.js$/.test(artifact.path));
  if (!mainAsset) {
    problems.push("no entry index-*.js asset found");
  }
  return problems;
}

export function scanBuildReport(artifacts: BuildArtifact[]): BuildScanReport {
  return {
    violations: [
      ...findDevtoolsViolations(artifacts),
      ...checkEntryArtifacts(artifacts),
    ],
    largestChunks: summarizeLargestChunks(artifacts),
  };
}
