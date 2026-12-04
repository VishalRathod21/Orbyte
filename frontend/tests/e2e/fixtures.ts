/**
 * Test data through the real API (same origin, via the Vite proxy). Each run uses unique emails
 * and workspace slugs, so runs never collide and no cleanup endpoint is needed.
 */
import {
  expect,
  type APIRequestContext,
  type BrowserContext,
  type Page,
  type Request as PlaywrightRequest,
} from "@playwright/test";

export const PASSWORD = "correct horse battery staple";
import { apiContext, COOKIES } from "./target";

const run = `${Date.now().toString(36)}${Math.floor(Math.random() * 1e4).toString(36)}`;
let counter = 0;

export interface Workspace {
  id: string;
  slug: string;
  name: string;
}

export interface Account {
  email: string;
  password: string;
  workspace: Workspace; // the workspace created at signup
  accessToken: string;
}

function unique(prefix: string): string {
  counter += 1;
  return `${prefix}-${run}-${counter}`;
}

async function api(): Promise<APIRequestContext> {
  return apiContext();
}

/** A new user who owns a new workspace. */
export async function signupOwner(label = "owner"): Promise<Account> {
  const ctx = await api();
  const slug = unique("e2e");
  const email = `${unique(label)}@example.com`;
  const res = await ctx.post("/v1/auth/signup", {
    data: {
      email,
      password: PASSWORD,
      full_name: `E2E ${label}`,
      organization_name: `E2E ${label} ${counter}`,
      organization_slug: slug,
    },
  });
  expect(res.status(), await res.text()).toBe(201);
  const body = await res.json();
  await ctx.dispose();
  return {
    email,
    password: PASSWORD,
    workspace: { id: body.tenant.id, slug: body.tenant.slug, name: body.tenant.name },
    accessToken: body.access_token,
  };
}

/** `inviter` invites `email` into the inviter's workspace with `role`; returns the raw token. */
export async function invite(inviter: Account, email: string, role: string): Promise<string> {
  const ctx = await api();
  const res = await ctx.post("/v1/invitations", {
    data: { email, role },
    headers: { Authorization: `Bearer ${inviter.accessToken}` },
  });
  expect(res.status(), await res.text()).toBe(201);
  const token = (await res.json()).token as string;
  await ctx.dispose();
  return token;
}

/** Accept an invitation with an existing account's password (adds a membership). */
export async function accept(token: string, password: string): Promise<void> {
  const ctx = await api();
  const res = await ctx.post("/v1/invitations/accept", { data: { token, password } });
  expect(res.status(), await res.text()).toBe(200);
  await ctx.dispose();
}

/** A user who belongs to their own workspace plus the given others (as admin). */
export async function memberOfMany(extra: number): Promise<{ user: Account; others: Account[] }> {
  const user = await signupOwner("multi");
  const others: Account[] = [];
  for (let i = 0; i < extra; i += 1) {
    const owner = await signupOwner(`ws${i}`);
    await accept(await invite(owner, user.email, "admin"), user.password);
    others.push(owner);
  }
  return { user, others };
}

/** Sign in through the real login form. */
export async function login(
  page: Page,
  account: { email: string; password: string },
  workspaceSlug?: string,
) {
  await page.goto("/login");
  await page.getByLabel("Email").fill(account.email);
  await page.getByLabel("Password").fill(account.password);
  if (workspaceSlug) {
    await page.getByRole("button", { name: "Signing in to a specific workspace?" }).click();
    await page.getByLabel("Workspace").fill(workspaceSlug);
  }
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/w\/[a-z0-9-]+$/);
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
}

export function csrfFrom(cookies: Awaited<ReturnType<BrowserContext["cookies"]>>): string {
  const csrf = cookies.find((c) => c.name === COOKIES.csrf);
  if (!csrf) throw new Error("no CSRF cookie");
  return csrf.value;
}

/** Count audit events of an action in a workspace (fresh API session of `account`). */
export async function auditCount(
  account: { email: string; password: string },
  slug: string,
  action: string,
) {
  const ctx = await api();
  const loginRes = await ctx.post("/v1/auth/login", {
    data: { email: account.email, password: account.password, tenant_slug: slug },
  });
  expect(loginRes.status()).toBe(200);
  const token = (await loginRes.json()).access_token as string;
  const res = await ctx.get(`/v1/audit-log?action=${encodeURIComponent(action)}&limit=100`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  expect(res.status(), await res.text()).toBe(200);
  const items = (await res.json()).items as unknown[];
  await ctx.dispose();
  return items.length;
}

/** Tracks /v1/auth/refresh requests in a browser context: count and maximum overlap. */
export function trackRefreshes(context: BrowserContext) {
  const state = { started: 0, finished: 0, inflight: 0, maxInflight: 0, statuses: [] as number[] };
  context.on("request", (req) => {
    if (!req.url().endsWith("/v1/auth/refresh")) return;
    state.started += 1;
    state.inflight += 1;
    state.maxInflight = Math.max(state.maxInflight, state.inflight);
  });
  const done = async (req: PlaywrightRequest) => {
    if (!req.url().endsWith("/v1/auth/refresh")) return;
    state.finished += 1;
    state.inflight -= 1;
    const res = await req.response();
    if (res) state.statuses.push(res.status());
  };
  context.on("requestfinished", done);
  context.on("requestfailed", done);
  return state;
}
