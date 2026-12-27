// Regenerates the committed OpenUI spec, runtime whitelist and Chinese system
// prompt from the adapter library. Usage (from apps/web):
//   node --experimental-strip-types src/generative-ui/generate-openui.node.ts
//   node --experimental-strip-types src/generative-ui/generate-openui.node.ts --check
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const webRoot = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const repoRoot = resolve(webRoot, "../..");

interface OpenUiArtifacts {
  specJson: string;
  promptText: string;
  runtimeLibraryJson: string;
}

interface ArtifactsModule {
  buildOpenUiArtifacts: () => OpenUiArtifacts;
}

const outputs = (artifacts: OpenUiArtifacts): Record<string, string> => ({
  "apps/web/src/generative-ui/generated/openui-spec.json": artifacts.specJson,
  "apps/web/src/generative-ui/generated/system-prompt.zh.txt": artifacts.promptText,
  "services/agent-runtime/runtime/app/presentation/generated/openui-library.json":
    artifacts.runtimeLibraryJson,
  "services/agent-runtime/runtime/app/presentation/generated/system-prompt.zh.txt":
    artifacts.promptText,
});

async function readOrNull(path: string): Promise<string | null> {
  try {
    return await readFile(path, "utf-8");
  } catch {
    return null;
  }
}

async function main() {
  const check = process.argv.includes("--check");
  const server = await createServer({
    root: webRoot,
    server: { middlewareMode: true },
    appType: "custom",
    logLevel: "error",
    optimizeDeps: { noDiscovery: true, include: [] },
  });
  let artifacts: OpenUiArtifacts;
  try {
    const module = (await server.ssrLoadModule(
      "/src/generative-ui/artifacts.ts",
    )) as ArtifactsModule;
    artifacts = module.buildOpenUiArtifacts();
  } finally {
    await server.close();
  }
  const files = outputs(artifacts);
  const drifted = [];
  for (const [relative, content] of Object.entries(files)) {
    const absolute = resolve(repoRoot, relative);
    const current = await readOrNull(absolute);
    if (current === content) continue;
    if (check) {
      drifted.push(relative);
    } else {
      await mkdir(dirname(absolute), { recursive: true });
      await writeFile(absolute, content, "utf-8");
      console.log(`wrote ${relative}`);
    }
  }
  if (check) {
    if (drifted.length > 0) {
      console.error(`OpenUI artifacts are stale (run \`make openui\`): ${drifted.join(", ")}`);
      process.exit(1);
    }
    console.log("OpenUI artifacts are up to date");
  }
}

main().catch((error: unknown) => {
  console.error(error);
  process.exit(1);
});
