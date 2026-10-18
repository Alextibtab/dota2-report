// ESM shim for the CJS-only `cssesc` package. Vite externalizes it in SSR and
// loads it via a file URL, which bypasses Deno's CJS handling
// (https://github.com/withastro/astro/issues/12394). Rewriting the specifier
// keeps the CJS wrapper in play.
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const cssesc = require("cssesc");

export default cssesc;
