// Adds the cloud demo's edge files to a finished frontend build, making it a Cloudflare Pages
// deployment directory:
//
//   node deploy/cloud-demo/pages/assemble.mjs [frontend/dist]
//
// Copies _worker.js, _routes.json, _headers and try-demo.css next to the built app. It refuses a
// build that would not work behind the worker (no HTML shell, or no CSP nonce placeholder), and
// one that already contains a file it would overwrite with different content.
import { copyFile, readFile, stat } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const dist = resolve(process.argv[2] ?? join(here, "..", "..", "..", "frontend", "dist"));
const files = [
  [join(here, "_worker.js"), "_worker.js"],
  [join(here, "static", "_routes.json"), "_routes.json"],
  [join(here, "static", "_headers"), "_headers"],
  [join(here, "static", "try-demo.css"), "try-demo.css"],
];

async function main() {
  const shell = await readFile(join(dist, "index.html"), "utf8").catch(() => null);
  if (shell === null) throw new Error(`${dist} has no index.html: build the frontend first`);
  if (!shell.includes("__NEXUS_CSP_NONCE__")) {
    throw new Error("index.html has no __NEXUS_CSP_NONCE__ placeholder: wrong or modified build");
  }
  JSON.parse(await readFile(files[1][0], "utf8")); // a broken routes file disables the worker
  for (const [from, name] of files) {
    const to = join(dist, name);
    const existing = await readFile(to).catch(() => null);
    if (existing !== null && !existing.equals(await readFile(from))) {
      throw new Error(`${to} exists with different content: not overwritten`);
    }
    await copyFile(from, to);
    console.log(`${name}  ${(await stat(to)).size} bytes`);
  }
  console.log(`Pages directory ready: ${dist}`);
}

main().catch((error) => {
  console.error(`error: ${error.message}`);
  process.exit(1);
});
