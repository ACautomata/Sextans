import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// Split the pinned OpenUI runtime (react-lang/lang-core/observability) and
// React itself into stable vendor chunks so application edits do not
// invalidate them. Packages that own lazy dynamic imports (lucide icon map,
// KaTeX, PrismRenderer) are intentionally left to Rollup's automatic splitting
// so their dynamic chunks stay lazy instead of being inlined into a manual
// chunk.
function manualChunks(id: string): string | undefined {
  if (!id.includes("node_modules")) return undefined;
  const normalized = id.replace(/\\/g, "/");
  if (
    /\/node_modules\/@openuidev\/(react-lang|lang-core|observability)\//.test(normalized)
  ) {
    return "openui-core";
  }
  if (/\/node_modules\/(react|react-dom|scheduler)\//.test(normalized)) {
    return "react-vendor";
  }
  return undefined;
}

export default defineConfig({
  plugins: [react()],
  build: {
    rollupOptions: {
      output: {
        manualChunks,
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      "/api": {
        target: process.env.VITE_API_PROXY_TARGET ?? "http://localhost:8000",
        changeOrigin: true,
      },
      "/healthz": {
        target: process.env.VITE_API_PROXY_TARGET ?? "http://localhost:8000",
        changeOrigin: true,
      },
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    css: true,
  },
});
