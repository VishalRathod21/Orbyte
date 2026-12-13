// Prepares a finished frontend build (frontend/dist) and api/_shell.html for Vercel:
//
//   node deploy/cloud-demo/vercel/assemble.mjs [frontend/dist]
//
// 1. Verifies dist/index.html exists and carries the __NEXUS_CSP_NONCE__ placeholder.
// 2. Copies deploy/cloud-demo/pages/static/try-demo.css into dist/try-demo.css.
// 3. Moves dist/index.html to api/_shell.html so Vercel's CDN does not serve the raw HTML
//    directly without a per-response CSP nonce and public-demo marker.
import { copyFile, mkdir, readFile, rm, stat } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const repo = resolve(here, "..", "..", "..");
const dist = resolve(process.argv[2] ?? join(repo, "frontend", "dist"));
const tryDemoCssSrc = join(repo, "deploy", "cloud-demo", "pages", "static", "try-demo.css");
const apiDir = join(repo, "api");
const shellDest = join(apiDir, "_shell.html");

async function main() {
  const indexPath = join(dist, "index.html");
  const shell = await readFile(indexPath, "utf8").catch(() => null);
  if (shell === null) throw new Error(`${dist} has no index.html: build the frontend first`);
  if (!shell.includes("__NEXUS_CSP_NONCE__")) {
    throw new Error("index.html has no __NEXUS_CSP_NONCE__ placeholder: wrong or modified build");
  }

  const cssDest = join(dist, "try-demo.css");
  const existingCss = await readFile(cssDest).catch(() => null);
  if (existingCss !== null && !existingCss.equals(await readFile(tryDemoCssSrc))) {
    throw new Error(`${cssDest} exists with different content: not overwritten`);
  }
  await copyFile(tryDemoCssSrc, cssDest);
  console.log(`try-demo.css  ${(await stat(cssDest)).size} bytes`);

  await mkdir(apiDir, { recursive: true });
  await copyFile(indexPath, shellDest);
  await rm(indexPath);
  console.log(`api/_shell.html  ${(await stat(shellDest)).size} bytes`);
  console.log(`Vercel output ready: ${dist}`);
}

main().catch((error) => {
  console.error(`error: ${error.message}`);
  process.exit(1);
});

