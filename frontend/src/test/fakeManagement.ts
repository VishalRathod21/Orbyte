/**
 * In-memory model of the management endpoints (tenant, members, roles, invitations, API keys,
 * password change), following the backend's rules (identity/management.py, service.py,
 * core/security/authorization.py):
 * - PATCH /v1/tenant REPLACES the settings object; credential-like keys are refused (422);
 * - nobody changes their own role; roles are assigned, changed or removed only at or below the
 *   actor's rank (403); the last owner can't be demoted or removed (409);
 * - invitations: one pending per email (409), an existing member is a conflict (409), the token
 *   is returned once;
 * - API keys: developer, member or viewer only (422), at or below the creator's rank (403), the
 *   secret is returned once;
 * - POST /v1/me/password: 401 for a wrong current password, 422 for the policy.
 */
import type { ApiKeyOut, InvitationOut, MemberOut, RoleOut, TenantDetail } from "@/api/types";
import type { Reply } from "./fakeDocuments";

export interface ManagementCaller {
  tenantId: string;
  userId: string;
  role: string;
  permissions: readonly string[];
}

export const ROLES: RoleOut[] = [
  { id: "r-owner", name: "owner", description: "Full control", rank: 100, permissions: [] },
  { id: "r-admin", name: "admin", description: "Administration", rank: 80, permissions: [] },
  { id: "r-developer", name: "developer", description: "Integrations", rank: 60, permissions: [] },
  { id: "r-member", name: "member", description: "Everyday use", rank: 40, permissions: [] },
  { id: "r-approver", name: "approver", description: "Approvals", rank: 30, permissions: [] },
  { id: "r-viewer", name: "viewer", description: "Read only", rank: 20, permissions: [] },
];

const rank = (role: string) => ROLES.find((r) => r.name === role)?.rank ?? -1;
const CREDENTIAL = /key|secret|token|password|credential/i;

function problem(status: number, detail = "Error"): Reply {
  return { status, body: { type: "about:blank", title: "Error", status, detail } };
}

export type AuditHook = (
  caller: ManagementCaller,
  action: string,
  resourceType: string,
  resourceId: string,
  details?: Record<string, unknown>,
) => void;

export class FakeManagement {
  #counter = 0;
  tenants = new Map<string, TenantDetail>();
  members: Array<MemberOut & { tenantId: string }> = [];
  invitations: Array<InvitationOut & { tenantId: string; token: string }> = [];
  apiKeys: Array<ApiKeyOut & { tenantId: string; secret: string }> = [];
  /** The signed-in user's password, for POST /v1/me/password. */
  password = "correct horse battery";
  audit: AuditHook = () => undefined;

  #id(prefix: string): string {
    this.#counter += 1;
    return `${prefix}0000000-0000-4000-8000-${this.#counter.toString().padStart(12, "0")}`;
  }

  tenant(id: string, slug: string, name: string): TenantDetail {
    let tenant = this.tenants.get(id);
    if (!tenant) {
      const now = new Date().toISOString();
      tenant = {
        id,
        slug,
        name,
        plan: "free",
        status: "active",
        settings: {},
        created_at: now,
        updated_at: now,
      };
      this.tenants.set(id, tenant);
    }
    return tenant;
  }

  addMember(
    tenantId: string,
    user: { id?: string; email: string; full_name: string },
    role: string,
  ): MemberOut {
    const member = {
      tenantId,
      membership_id: this.#id("b"),
      user: { id: user.id ?? this.#id("a"), email: user.email, full_name: user.full_name },
      role,
      status: "active",
      created_at: new Date().toISOString(),
    };
    this.members.push(member);
    return member;
  }

  handle(
    method: string,
    pathname: string,
    query: URLSearchParams,
    body: Record<string, unknown>,
    caller: ManagementCaller,
    tenantSeed: { slug: string; name: string },
  ): Reply | null {
    const has = (permission: string) => caller.permissions.includes(permission);
    const limit = Number(query.get("limit") ?? 50);
    const start = Number(query.get("cursor") ?? 0);
    const page = <T>(all: T[]): Reply => ({
      status: 200,
      body: {
        items: all.slice(start, start + limit),
        next_cursor: start + limit < all.length ? String(start + limit) : null,
      },
    });

    // ------------------------------------------------------------------ tenant
    if (pathname === "/v1/tenant") {
      const tenant = this.tenant(caller.tenantId, tenantSeed.slug, tenantSeed.name);
      if (method === "GET")
        return has("tenant:read") ? { status: 200, body: tenant } : problem(403);
      if (method === "PATCH") {
        if (!has("tenant:update")) return problem(403);
        const unknown = Object.keys(body).filter((k) => k !== "name" && k !== "settings");
        if (unknown.length)
          return {
            status: 422,
            body: { status: 422, detail: "Request validation failed", errors: [] },
          };
        const changed: string[] = [];
        if (typeof body.name === "string") {
          if (body.name.trim().length < 1 || body.name.length > 200)
            return problem(422, "Name must be 1-200 characters");
          tenant.name = body.name;
          changed.push("name");
        }
        if (body.settings !== undefined && body.settings !== null) {
          const settings = body.settings as Record<string, unknown>;
          if (Object.keys(settings).some((k) => CREDENTIAL.test(k))) {
            return problem(422, "Settings cannot contain credentials or secrets");
          }
          tenant.settings = { ...settings } as TenantDetail["settings"]; // replaces the whole object
          changed.push("settings");
        }
        tenant.updated_at = new Date().toISOString();
        this.audit(caller, "tenant.updated", "tenant", tenant.id, { changed });
        return { status: 200, body: { ...tenant } };
      }
    }

    // ------------------------------------------------------------------ roles, members
    if (pathname === "/v1/roles" && method === "GET") {
      return has("roles:read") ? { status: 200, body: ROLES } : problem(403);
    }
    if (pathname === "/v1/members" && method === "GET") {
      if (!has("members:read")) return problem(403);
      const status = query.get("status") ?? "active";
      const all = this.members
        .filter((m) => m.tenantId === caller.tenantId && (status === "all" || m.status === status))
        .map(({ tenantId: _t, ...member }) => member);
      return page(all);
    }
    const memberMatch = /^\/v1\/members\/([^/]+)$/.exec(pathname);
    if (memberMatch) {
      if (!has("members:manage")) return problem(403);
      const target = this.members.find(
        (m) =>
          m.membership_id === memberMatch[1] &&
          m.tenantId === caller.tenantId &&
          m.status === "active",
      );
      if (!target) return problem(404, "Not found");
      const owners = this.members.filter(
        (m) => m.tenantId === caller.tenantId && m.status === "active" && m.role === "owner",
      );
      const lastOwner = target.role === "owner" && owners.length === 1;
      if (method === "PATCH") {
        const role = String(body.role ?? "");
        if (rank(role) < 0) return problem(422, "Unknown role");
        if (target.user.id === caller.userId) return problem(403);
        if (rank(target.role) > rank(caller.role) || rank(role) > rank(caller.role))
          return problem(403);
        if (lastOwner && role !== "owner")
          return problem(409, "The organization must keep at least one owner");
        const previous = target.role;
        target.role = role;
        this.audit(caller, "member.role_changed", "membership", target.membership_id, {
          previous,
          new: role,
        });
        const { tenantId: _t, ...out } = target;
        return { status: 200, body: out };
      }
      if (method === "DELETE") {
        if (rank(target.role) > rank(caller.role)) return problem(403);
        if (lastOwner) return problem(409, "The organization must keep at least one owner");
        target.status = "revoked";
        for (const key of this.apiKeys) {
          if (
            key.tenantId === caller.tenantId &&
            key.created_by === target.user.id &&
            key.status === "active"
          ) {
            key.status = "revoked";
            key.revoked_at = new Date().toISOString();
          }
        }
        this.audit(caller, "member.removed", "membership", target.membership_id, {
          role: target.role,
        });
        return { status: 204 };
      }
    }

    // ------------------------------------------------------------------ invitations
    if (pathname === "/v1/invitations") {
      if (!has("members:manage")) return problem(403);
      if (method === "GET") {
        const status = query.get("status") ?? "pending";
        const all = this.invitations
          .filter(
            (i) => i.tenantId === caller.tenantId && (status === "all" || i.status === status),
          )
          .map(({ tenantId: _t, token: _k, ...invitation }) => invitation);
        return page(all);
      }
      if (method === "POST") {
        const email = String(body.email ?? "")
          .trim()
          .toLowerCase();
        const role = String(body.role ?? "");
        if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) {
          return {
            status: 422,
            body: {
              status: 422,
              detail: "Request validation failed",
              errors: [{ loc: ["body", "email"], msg: "invalid", type: "value_error" }],
            },
          };
        }
        if (rank(role) < 0) return problem(422, "Unknown role");
        if (rank(role) > rank(caller.role)) return problem(403);
        if (
          this.members.some(
            (m) =>
              m.tenantId === caller.tenantId && m.status === "active" && m.user.email === email,
          )
        ) {
          return problem(409, "This person is already a member");
        }
        if (
          this.invitations.some(
            (i) => i.tenantId === caller.tenantId && i.status === "pending" && i.email === email,
          )
        ) {
          return problem(409, "A pending invitation already exists for this email");
        }
        const now = Date.now();
        const invitation = {
          tenantId: caller.tenantId,
          token: `invite-token-${this.#id("t")}`,
          id: this.#id("c"),
          email,
          role,
          status: "pending",
          invited_by: caller.userId,
          created_at: new Date(now).toISOString(),
          expires_at: new Date(now + 7 * 86_400_000).toISOString(),
          accepted_at: null,
          revoked_at: null,
        };
        this.invitations.unshift(invitation);
        this.audit(caller, "invitation.created", "invitation", invitation.id, { email, role });
        const { tenantId: _t, token, ...out } = invitation;
        return { status: 201, body: { invitation: out, token } };
      }
    }
    const invitationMatch = /^\/v1\/invitations\/([^/]+)$/.exec(pathname);
    if (invitationMatch && method === "DELETE") {
      if (!has("members:manage")) return problem(403);
      const invitation = this.invitations.find(
        (i) => i.id === invitationMatch[1] && i.tenantId === caller.tenantId,
      );
      if (!invitation || invitation.status === "revoked") return problem(404, "Not found");
      if (invitation.status === "accepted") return problem(409, "Invitation was already accepted");
      invitation.status = "revoked";
      invitation.revoked_at = new Date().toISOString();
      this.audit(caller, "invitation.revoked", "invitation", invitation.id, {
        email: invitation.email,
      });
      return { status: 204 };
    }

    // ------------------------------------------------------------------ API keys
    if (pathname === "/v1/api-keys") {
      if (!has("apikeys:manage")) return problem(403);
      if (method === "GET") {
        const status = query.get("status") ?? "active";
        const all = this.apiKeys
          .filter(
            (k) => k.tenantId === caller.tenantId && (status === "all" || k.status === status),
          )
          .map(({ tenantId: _t, secret: _s, ...key }) => key);
        return page(all);
      }
      if (method === "POST") {
        const name = String(body.name ?? "").trim();
        const role = String(body.role ?? "");
        if (name.length < 1 || name.length > 100)
          return problem(422, "Name must be 1-100 characters");
        if (rank(role) < 0) return problem(422, "Unknown role");
        if (!["developer", "member", "viewer"].includes(role)) {
          return problem(422, "API keys may only use the developer, member or viewer roles");
        }
        if (rank(role) > rank(caller.role)) return problem(403);
        const prefix = `nxk${this.#counter.toString().padStart(9, "0")}`;
        const key = {
          tenantId: caller.tenantId,
          secret: `${prefix}.SECRET-${this.#id("s")}`,
          id: this.#id("e"),
          name,
          prefix,
          role,
          status: "active",
          created_by: caller.userId,
          created_at: new Date().toISOString(),
          expires_at: typeof body.expires_at === "string" ? body.expires_at : null,
          last_used_at: null,
          revoked_at: null,
        };
        this.apiKeys.unshift(key);
        this.audit(caller, "api_key.created", "api_key", key.id, { name, role, prefix });
        const { tenantId: _t, secret, ...out } = key;
        return { status: 201, body: { api_key: out, secret } };
      }
    }
    const keyMatch = /^\/v1\/api-keys\/([^/]+)$/.exec(pathname);
    if (keyMatch && method === "DELETE") {
      if (!has("apikeys:manage")) return problem(403);
      const key = this.apiKeys.find(
        (k) => k.id === keyMatch[1] && k.tenantId === caller.tenantId && k.status === "active",
      );
      if (!key) return problem(404, "Not found");
      key.status = "revoked";
      key.revoked_at = new Date().toISOString();
      this.audit(caller, "api_key.revoked", "api_key", key.id, { name: key.name });
      return { status: 204 };
    }

    // ------------------------------------------------------------------ password
    if (pathname === "/v1/me/password" && method === "POST") {
      const next = String(body.new_password ?? "");
      if (next.length < 12) return problem(422, "password must be at least 12 characters");
      if (next.length > 128) return problem(422, "password must be at most 128 characters");
      if (body.current_password !== this.password)
        return problem(401, "Current password is incorrect");
      this.password = next;
      this.audit(caller, "auth.password_changed", "user", caller.userId);
      return { status: 204 };
    }
    return null;
  }
}
