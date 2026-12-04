/**
 * Renders the real app (routes, providers, session runtime) against the fake backend, with a
 * memory router. Tabs share the backend's cookie jar, a Web Locks hub and a BroadcastChannel bus.
 */
import { render } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { Providers } from "@/app/Providers";
import { routes } from "@/app/router";
import { createSessionRuntime, type RuntimeEnvironment } from "@/auth/runtime";
import { Bus, FakeBackend, LockHub } from "./fakeBackend";

export interface World {
  server: FakeBackend;
  hub: LockHub;
  bus: Bus;
}

export function createWorld(): World {
  return { server: new FakeBackend(), hub: new LockHub(), bus: new Bus() };
}

export function environment(world: World, tabId: string): RuntimeEnvironment {
  return {
    fetch: world.server.fetch,
    locks: world.hub.view(tabId),
    createChannel: () => world.bus.open() as unknown as BroadcastChannel,
    readCsrf: () => world.server.jar.csrf ?? null,
    now: () => Date.now(),
    uploadTransport: world.server.uploadTransport,
  };
}

export function renderApp(path: string, world: World = createWorld(), tabId = "tab-ui") {
  const runtime = createSessionRuntime(environment(world, tabId));
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  const view = render(
    <Providers runtime={runtime}>
      <RouterProvider router={router} />
    </Providers>,
  );
  return { ...view, runtime, router, world, user: userEvent.setup() };
}

/** Sign the shared browser profile in (as if the user had logged in earlier). */
export async function signedIn(world: World): Promise<void> {
  await world.server.fetch("/v1/auth/login", {
    method: "POST",
    body: JSON.stringify({ email: "user@example.test", password: "correct horse battery" }),
  });
}
