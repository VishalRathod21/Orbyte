/**
 * Design-review preview mode (development only).
 *
 * `VITE_NEXUS_PREVIEW=1 npm run dev` runs the real app (routes, providers, session protocol)
 * against the in-memory fake backend from src/test/, seeded with a fictional workspace. It exists
 * so every screen can be reviewed and screenshotted without starting the backend stack.
 *
 * The data is fixture data, not a live system: the fakes follow the backend's rules closely but
 * are not the backend. main.tsx imports this module only when `import.meta.env.DEV` is true and
 * the flag is set, so a production build never contains it (`npm run size` checks dist/ for
 * "__nexusPreview").
 */
import { createSessionRuntime, type SessionRuntime } from "@/auth/runtime";
import { Bus, FakeBackend, LockHub, TENANTS } from "@/test/fakeBackend";
import { seedPreview } from "./seed";

declare global {
  interface Window {
    __nexusPreview?: { server: FakeBackend };
  }
}

export async function createPreviewRuntime(): Promise<SessionRuntime> {
  const server = new FakeBackend();
  // Long enough for skeletons to flash, short enough to feel like a fast local backend.
  server.latencyMs = 140;
  server.expiresIn = 3600;
  seedPreview(server, TENANTS.a.id);
  const signedOut = new URLSearchParams(window.location.search).has("signed-out");
  if (!signedOut) {
    await server.fetch("/v1/auth/login", {
      method: "POST",
      body: JSON.stringify({ email: "user@example.test", password: "correct horse battery" }),
    });
  }
  const hub = new LockHub();
  const bus = new Bus();
  window.__nexusPreview = { server };
  return createSessionRuntime({
    fetch: server.fetch,
    locks: hub.view("preview"),
    createChannel: () => bus.open() as unknown as BroadcastChannel,
    readCsrf: () => server.jar.csrf ?? null,
    now: () => Date.now(),
    uploadTransport: server.uploadTransport,
    renewalMarker: { read: () => null, set: () => undefined, clear: () => undefined },
  });
}
