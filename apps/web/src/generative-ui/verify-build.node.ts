// Verifies the production web build excludes the OpenUI devtools bootstrap.
// Usage (from apps/web, after `vite build`):
//   node --experimental-strip-types src/generative-ui/verify-build.node.ts
import { readdir, readFile } from "node:fs/promises";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { scanBuildReport, type BuildArtifact } from "./build-guard.ts";

const webRoot = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const distRoot = resolve(webRoot, "dist");
const TEXT_EXTENSIONS = [".html", ".js", ".mjs", ".css", ".json", ".txt", ".svg"];

async function collectFiles(directory: string): Promise<string[]> {
  const entries = await readdir(directory, { withFileTypes: true });
  const files: string[] = [];
  for (const entry of entries) {
    const absolute = join(directory, entry.name);
    if (entry.isDirectory()) {
      files.push(...(await collectFiles(absolute)));
    } else if (entry.isFile()) {
      files.push(absolute);
    }
  }
  return files;
}

async function readArtifacts(): Promise<BuildArtifact[]> {
  const files = await collectFiles(distRoot);
  const artifacts: BuildArtifact[] = [];
  for (const file of files) {
    if (!TEXT_EXTENSIONS.some((extension) => file.endsWith(extension))) continue;
    artifacts.push({
      path: relative(distRoot, file).replaceAll("\\", "/"),
      content: await readFile(file, "utf-8"),
    });
  }
  return artifacts;
}

async function main() {
  const artifacts = await readArtifacts();
  const report = scanBuildReport(artifacts);
  if (report.violations.length > 0) {
    console.error("OpenUI production build verification failed:");
    for (const violation of report.violations) console.error(`- ${violation}`);
    process.exit(1);
  }
  console.log(
    `OpenUI production build verified: ${artifacts.length} text assets, no devtools bootstrap.`,
  );
  for (const chunk of report.largestChunks) {
    console.log(`  ${chunk.path}: ${(chunk.bytes / 1024).toFixed(2)} KiB`);
  }
}

main().catch((error: unknown) => {
  console.error(error);
  process.exit(1);
});
