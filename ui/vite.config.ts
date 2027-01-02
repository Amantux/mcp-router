import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import pkg from "./package.json" with { type: "json" };

const BACKEND = "http://localhost:8400";

// Dev server is pinned to 5180 (strictPort: fail rather than drift to another
// port). /api, /mcp, /healthz and /metrics are proxied to the FastAPI backend.
export default defineConfig(({ mode }) => ({
  plugins: [react()],
  // D6: the Docker build passes VITE_APP_VERSION (from pyproject.toml); a local build
  // falls back to package.json, kept equal to pyproject.toml by a lockstep test.
  define: {
    "import.meta.env.VITE_APP_VERSION": JSON.stringify(loadEnv(mode, ".", "VITE_").VITE_APP_VERSION || pkg.version),
  },
  server: {
    port: 5180,
    strictPort: true,
    proxy: {
      "/api": BACKEND,
      "/mcp": BACKEND,
      "/healthz": BACKEND,
      "/metrics": BACKEND,
    },
  },
  preview: { port: 5180, strictPort: true },
  build: {
    // Fluent v9 is one ~600 kB barrel chunk (~155 kB gzip); acceptable for a
    // localhost admin tool. The enforced per-chunk budgets live in
    // scripts/check-bundle.mjs (`npm run check:bundle` after a build); this
    // warning sits at the fluent budget so a regression past it also warns here.
    chunkSizeWarningLimit: 625, // kB (= the 610 KiB fluent budget)
    rolldownOptions: {
      output: {
        // Vite 8 bundles with rolldown; the old rollupOptions/manualChunks object
        // form is gone. Keep the react/fluent split with code-splitting groups.
        codeSplitting: {
          groups: [
            {
              name: "react",
              test: /[\\/]node_modules[\\/](react|react-dom|react-router|scheduler|cookie|set-cookie-parser)[\\/]/,
            },
            {
              name: "fluent",
              test: /[\\/]node_modules[\\/](@fluentui|@griffel)[\\/]/,
            },
          ],
        },
      },
    },
  },
}));
