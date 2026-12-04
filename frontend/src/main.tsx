// The optical-size build: one family that is a text face small and a display face large.
import "@fontsource-variable/inter/opsz.css";
import "@fontsource/jetbrains-mono/400.css";
import "./styles/index.css";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { RouterProvider } from "react-router/dom";
import { Providers } from "./app/Providers";
import { createAppRouter } from "./app/router";
import { createSessionRuntime } from "./auth/runtime";
import { applyCspNonce } from "./lib/cspNonce";

// Before anything renders: let the dialog scroll lock's <style> carry the server's nonce.
applyCspNonce();

// Design-review preview (src/preview/previewRuntime.ts): development server only, opt-in with
// VITE_NEXUS_PREVIEW=1. The condition is static in a production build, so the module is dropped.
const runtime =
  import.meta.env.DEV && import.meta.env.VITE_NEXUS_PREVIEW === "1"
    ? await (await import("./preview/previewRuntime")).createPreviewRuntime()
    : createSessionRuntime();

// Test hooks exist in development and in the `e2e` build mode (vite build --mode e2e), which
// lets the full browser suite run against the production web server. A production build
// compiles this branch away; `npm run size` fails if "__nexusDev" ever reaches dist/.
if (import.meta.env.DEV || import.meta.env.MODE === "e2e") {
  const { installDevHooks } = await import("./app/devHooks");
  installDevHooks(runtime);
}

const router = createAppRouter();
const root = document.getElementById("root");
if (!root) throw new Error("#root missing from index.html");

createRoot(root).render(
  <StrictMode>
    <Providers runtime={runtime}>
      <RouterProvider router={router} />
    </Providers>
  </StrictMode>,
);
