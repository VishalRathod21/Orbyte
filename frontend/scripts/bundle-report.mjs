// Bundle size report and budget check for dist/ (run `npm run build` first, then `npm run size`).
//
// "Initial" JavaScript is what index.html makes every visitor download before any route renders:
// the entry script plus its modulepreload links. Everything else in dist/assets is loaded on
// demand by a route. Sizes are gzip level 9 of the built files, which is what the web server's
// gzip produces within a few percent.
//
// Exits 1 when a budget is exceeded, so CI can run it.
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { gzipSync } from "node:zlib";

const BUDGET = {
  initialJs: 200_000, // G2.19 target for the initial download
  lazyChunk: 45_000, // no on-demand chunk may be larger than this
  // Dev hooks, the design-review preview (fake backend) and source maps never ship.
  forbidden: ["__nexusDev", "__nexusPreview", "FakeBackend", "sourceMappingURL"],
};

const dist = new URL("../dist/", import.meta.url);
const gz = (file) => gzipSync(readFileSync(new URL(file, dist)), { level: 9 }).length;
const kb = (bytes) => `${(bytes / 1000).toFixed(1)} kB`.padStart(9);

const html = readFileSync(new URL("index.html", dist), "utf8");
const initial = [...html.matchAll(/(?:src|href)="\/(assets\/[^"]+\.js)"/g)].map((m) => m[1]);
const css = [...html.matchAll(/href="\/(assets\/[^"]+\.css)"/g)].map((m) => m[1]);
const all = readdirSync(new URL("assets/", dist))
  .filter((name) => name.endsWith(".js"))
  .map((name) => `assets/${name}`);
const lazy = all.filter((file) => !initial.includes(file));

const failures = [];
const section = (title, files) => {
  const rows = files.map((file) => [file, gz(file)]).sort((a, b) => b[1] - a[1]);
  const total = rows.reduce((sum, [, size]) => sum + size, 0);
  console.log(`\n${title} (${rows.length} files, ${kb(total).trim()} gzip)`);
  for (const [file, size] of rows) console.log(`  ${kb(size)}  ${file}`);
  return { rows, total };
};

const initialJs = section("Initial JavaScript", initial);
section("Initial CSS", css);
const lazyJs = section("On-demand JavaScript", lazy);

if (initialJs.total > BUDGET.initialJs) {
  failures.push(
    `initial JavaScript ${kb(initialJs.total).trim()} exceeds ${kb(BUDGET.initialJs).trim()}`,
  );
}
for (const [file, size] of lazyJs.rows) {
  if (size > BUDGET.lazyChunk) {
    failures.push(
      `${file} is ${kb(size).trim()}, over the ${kb(BUDGET.lazyChunk).trim()} chunk budget`,
    );
  }
}
for (const file of [...all, "index.html", "theme-init.js"]) {
  const text = readFileSync(new URL(file, dist), "utf8");
  for (const needle of BUDGET.forbidden) {
    if (text.includes(needle)) failures.push(`${file} contains "${needle}"`);
  }
}
// The app is same-origin only: a built file must never name a development host.
for (const file of [...all, "index.html"]) {
  const text = readFileSync(new URL(file, dist), "utf8");
  if (/(?:localhost|127\.0\.0\.1):\d+/.test(text)) failures.push(`${file} names a local host`);
}

// Chunks must not import each other in a cycle: evaluation order then decides whether a library
// is defined when it is first used, and a wrong order is a blank page (a G2.19 finding).
const imports = new Map(
  all.map((file) => [
    file,
    [...readFileSync(new URL(file, dist), "utf8").matchAll(/from"\.\/([^"]+\.js)"/g)].map(
      (m) => `assets/${m[1]}`,
    ),
  ]),
);
const visiting = new Set();
const finished = new Set();
const findCycle = (file, trail) => {
  if (finished.has(file)) return null;
  if (visiting.has(file)) return [...trail.slice(trail.indexOf(file)), file];
  visiting.add(file);
  for (const next of imports.get(file) ?? []) {
    const cycle = findCycle(next, [...trail, file]);
    if (cycle) return cycle;
  }
  visiting.delete(file);
  finished.add(file);
  return null;
};
for (const file of all) {
  const cycle = findCycle(file, []);
  if (cycle) {
    failures.push(`chunks import each other in a cycle: ${cycle.join(" -> ")}`);
    break;
  }
}
// An inlined data: URI would be blocked by the Content-Security-Policy.
for (const name of readdirSync(new URL("assets/", dist)).filter((n) => n.endsWith(".css"))) {
  if (/url\(["']?data:/.test(readFileSync(new URL(`assets/${name}`, dist), "utf8"))) {
    failures.push(`assets/${name} embeds a data: URI`);
  }
}

console.log(
  `\nAll JavaScript: ${kb(initialJs.total + lazyJs.total).trim()} gzip in ${all.length} files`,
);
if (failures.length > 0) {
  console.error(`\nBudget check FAILED:\n${failures.map((f) => `  - ${f}`).join("\n")}`);
  process.exit(1);
}
console.log(
  `Budget check passed (initial <= ${kb(BUDGET.initialJs).trim()}, chunk <= ${kb(BUDGET.lazyChunk).trim()}).`,
);
