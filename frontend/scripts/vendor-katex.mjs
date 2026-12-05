// Copies the KaTeX dist that the participant page (framework-free Django
// template) loads on demand into the backend's static files, and records the
// exact npm version in VERSION. Run after EVERY `katex` update in
// package.json (the e2e spec math-participant checks both versions match):
//   node scripts/vendor-katex.mjs   (from frontend/, needs node_modules)
// Only woff2 fonts are vendored; the CSS also lists woff/ttf fallbacks, which
// every supported browser skips in favour of woff2.
import { cpSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const pkgDir = join(here, "..", "node_modules", "katex");
const dest = join(here, "..", "..", "backend", "common", "static", "vendor", "katex");

rmSync(dest, { recursive: true, force: true });
mkdirSync(join(dest, "contrib"), { recursive: true });
mkdirSync(join(dest, "fonts"), { recursive: true });

const dist = join(pkgDir, "dist");
for (const f of ["katex.min.js", "katex.min.css"]) cpSync(join(dist, f), join(dest, f));
cpSync(join(dist, "contrib", "auto-render.min.js"), join(dest, "contrib", "auto-render.min.js"));
for (const f of readdirSync(join(dist, "fonts")).filter((n) => n.endsWith(".woff2"))) {
  cpSync(join(dist, "fonts", f), join(dest, "fonts", f));
}
cpSync(join(pkgDir, "LICENSE"), join(dest, "LICENSE"));
const { version } = JSON.parse(readFileSync(join(pkgDir, "package.json"), "utf8"));
writeFileSync(join(dest, "VERSION"), version + "\n");
console.log(`vendored katex ${version} -> ${dest}`);
