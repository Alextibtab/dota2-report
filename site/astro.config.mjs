import { fileURLToPath } from "node:url";
import { defineConfig } from "astro/config";

// Static output: build to ./dist and deploy on Deno Deploy (static site)
// or serve with `deno task serve`.
export default defineConfig({
  output: "static",
  vite: {
    plugins: [await import("@tailwindcss/vite").then((m) => m.default())],
    resolve: {
      alias: {
        cssesc: fileURLToPath(new URL("./src/shims/cssesc.mjs", import.meta.url)),
      },
    },
  },
});
