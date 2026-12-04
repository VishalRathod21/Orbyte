/** Unit tests for the Settings and Activity helpers. */
import { describe, expect, it, vi } from "vitest";
import { ApiClient } from "@/api/client";
import type { RoleOut, TenantDetail } from "@/api/types";
import { TokenStore } from "@/auth/tokenStore";
import { actionLabel, actorLabel, detailRows } from "@/features/activity/actions";
import { auditQuery } from "@/features/activity/ActivityPage";
import { ROLES } from "@/test/fakeManagement";
import { passwordSchema } from "./AccountSections";
import { assignableRoles, rankOf, settingEnabled, writeSetting } from "./queries";

function jwt(sid: string) {
  const enc = (v: unknown) => btoa(JSON.stringify(v)).replace(/=+$/, "");
  return `${enc({ alg: "EdDSA" })}.${enc({ sub: "u-1", tid: "t-1", sid, exp: 0 })}.sig`;
}

function client(responses: Response[]) {
  const tokens = new TokenStore();
  tokens.set(
    TokenStore.grantFrom({ access_token: jwt("s-1"), csrf_token: "c", expires_in: 900 }, 0)!,
  );
  const sent: Array<{ url: string; method: string; body: unknown }> = [];
  const refresh = vi.fn(async () => {});
  const onUnauthorized = vi.fn();
  const api = new ApiClient({
    tokens,
    refresh,
    onUnauthorized,
    fetch: (async (url: string, init: RequestInit) => {
      sent.push({
        url,
        method: init.method ?? "GET",
        body: init.body ? JSON.parse(String(init.body)) : undefined,
      });
      const next = responses.shift();
      if (!next) throw new Error("unexpected request");
      return next;
    }) as typeof fetch,
  });
  return { api, sent, refresh, onUnauthorized, tokens };
}

const json = (status: number, body: unknown = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

const tenant = (settings: Record<string, unknown>): TenantDetail => ({
  id: "t",
  slug: "acme",
  name: "Acme",
  plan: "free",
  status: "active",
  settings: settings as TenantDetail["settings"],
  created_at: "2026-11-01T00:00:00Z",
  updated_at: "2026-11-01T00:00:00Z",
});

describe("writeSetting never overwrites unrelated settings", () => {
  it("re-reads the settings and changes only the one key", async () => {
    const before = { external_inference_enabled: true, retention_days: 30, nested: { a: 1 } };
    const { api, sent } = client([
      json(200, tenant(before)),
      json(200, tenant({ ...before, quality_models_enabled: true })),
    ]);
    await writeSetting(api, "quality_models_enabled", true);
    expect(sent.map((s) => `${s.method} ${s.url}`)).toEqual(["GET /v1/tenant", "PATCH /v1/tenant"]);
    expect(sent[1]!.body).toEqual({ settings: { ...before, quality_models_enabled: true } });
  });

  it("turning a setting off removes only that key (the backend opts in for exactly true)", async () => {
    const before = { quality_models_enabled: true, external_inference_enabled: true };
    const { api, sent } = client([
      json(200, tenant(before)),
      json(200, tenant({ external_inference_enabled: true })),
    ]);
    await writeSetting(api, "quality_models_enabled", false);
    expect(sent[1]!.body).toEqual({ settings: { external_inference_enabled: true } });
  });

  it("does not write when the read fails", async () => {
    const { api, sent } = client([json(503, { status: 503 })]);
    await expect(writeSetting(api, "quality_models_enabled", true)).rejects.toMatchObject({
      status: 503,
    });
    expect(sent).toHaveLength(1);
  });

  it("treats only the JSON value true as enabled", () => {
    expect(settingEnabled(tenant({ quality_models_enabled: true }), "quality_models_enabled")).toBe(
      true,
    );
    for (const value of [1, "true", "yes", null, false]) {
      expect(
        settingEnabled(tenant({ quality_models_enabled: value }), "quality_models_enabled"),
      ).toBe(false);
    }
    expect(settingEnabled(undefined, "quality_models_enabled")).toBe(false);
  });
});

describe("401 as a business answer", () => {
  it("normally refreshes and ends the session on a second 401", async () => {
    const { api, refresh, onUnauthorized } = client([json(401), json(401)]);
    await expect(api.post("/v1/anything", {})).rejects.toMatchObject({ kind: "session-ended" });
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("with unauthorizedIsError, a wrong password neither refreshes nor signs the user out", async () => {
    const { api, refresh, onUnauthorized, sent } = client([
      json(401, { status: 401, detail: "Current password is incorrect" }),
    ]);
    await expect(
      api.post(
        "/v1/me/password",
        { current_password: "x", new_password: "y" },
        { unauthorizedIsError: true },
      ),
    ).rejects.toMatchObject({ kind: "http", status: 401 });
    expect(refresh).not.toHaveBeenCalled();
    expect(onUnauthorized).not.toHaveBeenCalled();
    expect(sent).toHaveLength(1);
  });
});

describe("role rules mirror the backend", () => {
  const roles: RoleOut[] = ROLES;
  it("offers roles at or below the caller's rank, highest first", () => {
    expect(assignableRoles(roles, "owner").map((r) => r.name)).toEqual([
      "owner",
      "admin",
      "developer",
      "member",
      "approver",
      "viewer",
    ]);
    expect(assignableRoles(roles, "admin").map((r) => r.name)).toEqual([
      "admin",
      "developer",
      "member",
      "approver",
      "viewer",
    ]);
    expect(assignableRoles(roles, "member").map((r) => r.name)).toEqual([
      "member",
      "approver",
      "viewer",
    ]);
    expect(assignableRoles(undefined, "owner")).toEqual([]);
    expect(assignableRoles(roles, "unknown-role")).toEqual([]);
    expect(rankOf(roles, "admin")).toBe(80);
  });
});

describe("password form rules", () => {
  const parse = (v: Record<string, string>) => passwordSchema.safeParse(v);
  it("requires the current password, 12 to 128 characters, a matching confirmation and a change", () => {
    expect(
      parse({
        current_password: "old password here",
        new_password: "a brand new passphrase",
        confirm: "a brand new passphrase",
      }).success,
    ).toBe(true);
    expect(
      parse({
        current_password: "",
        new_password: "a brand new passphrase",
        confirm: "a brand new passphrase",
      }).success,
    ).toBe(false);
    expect(parse({ current_password: "x", new_password: "short", confirm: "short" }).success).toBe(
      false,
    );
    expect(
      parse({ current_password: "x", new_password: "a".repeat(129), confirm: "a".repeat(129) })
        .success,
    ).toBe(false);
    expect(
      parse({
        current_password: "x",
        new_password: "a brand new passphrase",
        confirm: "different passphrase!",
      }).success,
    ).toBe(false);
    expect(
      parse({
        current_password: "same passphrase 123",
        new_password: "same passphrase 123",
        confirm: "same passphrase 123",
      }).success,
    ).toBe(false);
  });
});

describe("activity helpers", () => {
  it("builds the API query from valid URL filters only", () => {
    const q = auditQuery(
      new URLSearchParams(
        "action=document.deleted&outcome=denied&resource_type=document&from=2026-11-01&to=2026-11-02",
      ),
    );
    expect(q).toMatchObject({
      action: "document.deleted",
      outcome: "denied",
      resource_type: "document",
    });
    expect(new Date(q.from!).getTime()).toBeLessThan(new Date(q.to!).getTime());
    expect(
      auditQuery(
        new URLSearchParams("action=drop%20table&outcome=maybe&resource_type=../x&from=yesterday"),
      ),
    ).toEqual({});
  });

  it("names actors only from real data", () => {
    const directory = new Map([["u-2", { email: "ada@example.test", full_name: "Ada Lovelace" }]]);
    expect(actorLabel({ actor_type: "user", actor_id: "u-1" }, "u-1", directory)).toBe("You");
    expect(actorLabel({ actor_type: "user", actor_id: "u-2" }, "u-1", directory)).toBe(
      "Ada Lovelace",
    );
    expect(actorLabel({ actor_type: "user", actor_id: "u-9" }, "u-1", directory)).toBe("A member");
    expect(actorLabel({ actor_type: "api_key", actor_id: "k" }, "u-1")).toBe("An API key");
    expect(actorLabel({ actor_type: "anonymous", actor_id: null }, "u-1")).toBe(
      "Someone not signed in",
    );
    expect(actorLabel({ actor_type: "robot", actor_id: null }, "u-1")).toBe("robot");
  });

  it("shows unknown actions by their code and hides secret-looking detail values", () => {
    expect(actionLabel("member.removed")).toBe("removed a member");
    expect(actionLabel("brand.new_event")).toBe("brand.new_event");
    expect(
      detailRows({
        changed: ["settings"],
        previous: "flagged",
        count: 2,
        missing: null,
        reset_token: "abc",
        password_hash: "x",
      } as never),
    ).toEqual([
      ["changed", '["settings"]'],
      ["previous", "flagged"],
      ["count", "2"],
      ["missing", "none"],
      ["reset_token", "hidden"],
      ["password_hash", "hidden"],
    ]);
  });
});
