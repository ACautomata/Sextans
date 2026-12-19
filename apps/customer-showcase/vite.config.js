import { defineConfig } from "vite";

export default defineConfig({
  // The project site is hosted below /Sextans/ rather than at the domain root.
  base: "./",
  build: {
    outDir: "dist",
    emptyOutDir: true,
  },
});
