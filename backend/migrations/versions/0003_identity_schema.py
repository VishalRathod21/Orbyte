"""Identity schema: tenants, users, roles, memberships, sessions, tokens, invitations, API keys.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-21

Binding design: plan §18.3-18.5 and §18.4a (permission matrix), ADR-0011, ADR-0012.

Security properties enforced *in the database*:
* ENABLE + FORCE row-level security on every table here; policies use the 0002 helpers, so a
  missing or malformed context yields zero rows and rejected writes.
* Pre-auth clauses are SELECT-only policies keyed on one capability setting each (equality).
* Composite foreign keys (tenant_id, x) prevent cross-tenant references (FK checks bypass RLS).
  Sessions, API keys and invitations reference memberships(tenant_id, user_id): only members of
  a tenant can own sessions/keys or invite in it.
* Triggers reject roles belonging to another tenant, and restrict API-key roles.
* Least privilege for nexus_app: default table privileges are revoked and replaced by SELECT plus
  column-level INSERT/UPDATE on mutable columns only. No DELETE or TRUNCATE anywhere; no writes
  on roles/role_permissions; no access to the seed function.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Tables in creation order (dropped in reverse).
TABLES = (
    "tenants",
    "users",
    "roles",
    "role_permissions",
    "memberships",
    "auth_sessions",
    "refresh_tokens",
    "invitations",
    "api_keys",
)

_HELPER_FUNCTIONS = """
CREATE FUNCTION public.nexus_set_updated_at() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
BEGIN
    NEW.updated_at := pg_catalog.now();
    RETURN NEW;
END
$fn$;

-- A role is assignable to a tenant row only if it is a system role or belongs to that tenant.
-- Runs as the invoker, so it also only "sees" roles visible under the caller's RLS context.
CREATE FUNCTION public.nexus_check_role_tenant() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
DECLARE
    role_found boolean;
    role_tenant uuid;
BEGIN
    SELECT true, r.tenant_id INTO role_found, role_tenant
    FROM public.roles AS r WHERE r.id = NEW.role_id;
    IF role_found IS NULL THEN
        RAISE EXCEPTION 'role is not available to this tenant'
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    IF role_tenant IS NOT NULL AND role_tenant <> NEW.tenant_id THEN
        RAISE EXCEPTION 'role belongs to a different tenant'
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    RETURN NEW;
END
$fn$;

-- API keys may only carry the developer, member or viewer system roles (ADR-0012).
CREATE FUNCTION public.nexus_check_api_key_role() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
DECLARE
    role_name text;
    role_tenant uuid;
BEGIN
    SELECT r.name, r.tenant_id INTO role_name, role_tenant
    FROM public.roles AS r WHERE r.id = NEW.role_id;
    IF NOT FOUND OR role_tenant IS NOT NULL
       OR role_name NOT IN ('developer', 'member', 'viewer') THEN
        RAISE EXCEPTION 'API keys may only use the developer, member or viewer roles'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$fn$;
"""

_TABLES_DDL = r"""
CREATE TABLE public.tenants (
    id          uuid PRIMARY KEY,
    slug        citext NOT NULL,
    name        text NOT NULL,
    plan        text NOT NULL DEFAULT 'free',
    status      text NOT NULL DEFAULT 'active',
    settings    jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_tenants_slug UNIQUE (slug),
    -- citext regex matching is case-insensitive, so cast to text to enforce lowercase slugs.
    CONSTRAINT ck_tenants_slug_format
        CHECK (slug::text ~ '^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$'),
    CONSTRAINT ck_tenants_name CHECK (char_length(btrim(name)) BETWEEN 1 AND 200),
    CONSTRAINT ck_tenants_plan CHECK (plan ~ '^[a-z][a-z0-9_]{0,31}$'),
    CONSTRAINT ck_tenants_status CHECK (status IN ('active', 'suspended')),
    CONSTRAINT ck_tenants_settings
        CHECK (jsonb_typeof(settings) = 'object' AND octet_length(settings::text) <= 16384)
);

CREATE TABLE public.users (
    id                 uuid PRIMARY KEY,
    email              citext NOT NULL,
    password_hash      text NULL,
    full_name          text NOT NULL DEFAULT '',
    is_platform_admin  boolean NOT NULL DEFAULT false,
    status             text NOT NULL DEFAULT 'active',
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    last_login_at      timestamptz NULL,
    CONSTRAINT uq_users_email UNIQUE (email),
    CONSTRAINT ck_users_email
        CHECK (char_length(email::text) <= 320 AND email::text ~ '^[^@\s]+@[^@\s]+$'),
    -- Defence in depth: only Argon2id PHC strings can be stored, never plaintext (NULL = SSO-only).
    CONSTRAINT ck_users_password_hash
        CHECK (password_hash IS NULL OR password_hash LIKE '$argon2id$%'),
    CONSTRAINT ck_users_full_name CHECK (char_length(full_name) <= 200),
    CONSTRAINT ck_users_status CHECK (status IN ('active', 'disabled'))
);

CREATE TABLE public.roles (
    id           uuid PRIMARY KEY,
    tenant_id    uuid NULL REFERENCES public.tenants (id),
    name         text NOT NULL,
    description  text NOT NULL DEFAULT '',
    rank         smallint NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    -- NULLS NOT DISTINCT: two global (tenant_id IS NULL) roles cannot share a name.
    CONSTRAINT uq_roles_tenant_id_name UNIQUE NULLS NOT DISTINCT (tenant_id, name),
    CONSTRAINT ck_roles_name CHECK (name ~ '^[a-z][a-z0-9_]{1,31}$'),
    CONSTRAINT ck_roles_rank CHECK (rank BETWEEN 0 AND 1000),
    CONSTRAINT ck_roles_description CHECK (char_length(description) <= 500)
);

CREATE TABLE public.role_permissions (
    role_id     uuid NOT NULL REFERENCES public.roles (id) ON DELETE CASCADE,
    permission  text NOT NULL,
    CONSTRAINT pk_role_permissions PRIMARY KEY (role_id, permission),
    CONSTRAINT ck_role_permissions_permission CHECK (permission ~ '^[a-z_]+:[a-z_]+$')
);

CREATE TABLE public.memberships (
    id                uuid PRIMARY KEY,
    tenant_id         uuid NOT NULL REFERENCES public.tenants (id),
    user_id           uuid NOT NULL REFERENCES public.users (id),
    role_id           uuid NOT NULL REFERENCES public.roles (id),
    status            text NOT NULL DEFAULT 'active',
    last_accessed_at  timestamptz NULL,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_memberships_tenant_id_user_id UNIQUE (tenant_id, user_id),
    CONSTRAINT uq_memberships_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT ck_memberships_status CHECK (status IN ('active', 'revoked'))
);
CREATE INDEX ix_memberships_user_id ON public.memberships (user_id);

CREATE TABLE public.auth_sessions (
    id              uuid PRIMARY KEY,
    tenant_id       uuid NOT NULL,
    user_id         uuid NOT NULL REFERENCES public.users (id),
    created_at      timestamptz NOT NULL DEFAULT now(),
    last_used_at    timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz NOT NULL,
    revoked_at      timestamptz NULL,
    revoked_reason  text NULL,
    ip              inet NULL,
    user_agent      text NULL,
    CONSTRAINT uq_auth_sessions_tenant_id_id UNIQUE (tenant_id, id),
    -- A session can only exist for a member of its tenant.
    CONSTRAINT fk_auth_sessions_membership FOREIGN KEY (tenant_id, user_id)
        REFERENCES public.memberships (tenant_id, user_id),
    CONSTRAINT ck_auth_sessions_expiry CHECK (expires_at > created_at),
    CONSTRAINT ck_auth_sessions_revocation
        CHECK ((revoked_at IS NULL) = (revoked_reason IS NULL)),
    CONSTRAINT ck_auth_sessions_revoked_reason
        CHECK (revoked_reason IS NULL OR revoked_reason ~ '^[a-z_]{1,64}$'),
    CONSTRAINT ck_auth_sessions_user_agent
        CHECK (user_agent IS NULL OR char_length(user_agent) <= 512)
);
CREATE INDEX ix_auth_sessions_user_id ON public.auth_sessions (user_id);

CREATE TABLE public.refresh_tokens (
    id           uuid PRIMARY KEY,
    tenant_id    uuid NOT NULL,
    session_id   uuid NOT NULL,
    token_hash   bytea NOT NULL,
    expires_at   timestamptz NOT NULL,
    used_at      timestamptz NULL,
    replaced_by  uuid NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_refresh_tokens_token_hash UNIQUE (token_hash),
    CONSTRAINT uq_refresh_tokens_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT fk_refresh_tokens_session FOREIGN KEY (tenant_id, session_id)
        REFERENCES public.auth_sessions (tenant_id, id),
    CONSTRAINT fk_refresh_tokens_replaced_by FOREIGN KEY (tenant_id, replaced_by)
        REFERENCES public.refresh_tokens (tenant_id, id),
    CONSTRAINT ck_refresh_tokens_hash_length CHECK (octet_length(token_hash) = 32),
    CONSTRAINT ck_refresh_tokens_replacement CHECK (replaced_by IS NULL OR used_at IS NOT NULL),
    CONSTRAINT ck_refresh_tokens_expiry CHECK (expires_at > created_at)
);
CREATE INDEX ix_refresh_tokens_session ON public.refresh_tokens (tenant_id, session_id);

CREATE TABLE public.invitations (
    id           uuid PRIMARY KEY,
    tenant_id    uuid NOT NULL REFERENCES public.tenants (id),
    email        citext NOT NULL,
    role_id      uuid NOT NULL REFERENCES public.roles (id),
    token_hash   bytea NOT NULL,
    invited_by   uuid NOT NULL,
    expires_at   timestamptz NOT NULL,
    accepted_at  timestamptz NULL,
    accepted_by  uuid NULL REFERENCES public.users (id),
    revoked_at   timestamptz NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_invitations_token_hash UNIQUE (token_hash),
    -- Only a member of the tenant can be recorded as the inviter.
    CONSTRAINT fk_invitations_inviter FOREIGN KEY (tenant_id, invited_by)
        REFERENCES public.memberships (tenant_id, user_id),
    CONSTRAINT ck_invitations_email
        CHECK (char_length(email::text) <= 320 AND email::text ~ '^[^@\s]+@[^@\s]+$'),
    CONSTRAINT ck_invitations_hash_length CHECK (octet_length(token_hash) = 32),
    CONSTRAINT ck_invitations_expiry CHECK (expires_at > created_at),
    CONSTRAINT ck_invitations_final_state CHECK (accepted_at IS NULL OR revoked_at IS NULL),
    CONSTRAINT ck_invitations_acceptance CHECK ((accepted_at IS NULL) = (accepted_by IS NULL))
);
CREATE UNIQUE INDEX uq_invitations_pending_email ON public.invitations (tenant_id, email)
    WHERE accepted_at IS NULL AND revoked_at IS NULL;

CREATE TABLE public.api_keys (
    id            uuid PRIMARY KEY,
    tenant_id     uuid NOT NULL REFERENCES public.tenants (id),
    name          text NOT NULL,
    prefix        text NOT NULL,
    key_hash      bytea NOT NULL,
    role_id       uuid NOT NULL REFERENCES public.roles (id),
    created_by    uuid NOT NULL,
    expires_at    timestamptz NULL,
    last_used_at  timestamptz NULL,
    revoked_at    timestamptz NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_api_keys_prefix UNIQUE (prefix),
    CONSTRAINT uq_api_keys_tenant_id_id UNIQUE (tenant_id, id),
    -- Only a member of the tenant can be recorded as the key's creator.
    CONSTRAINT fk_api_keys_creator FOREIGN KEY (tenant_id, created_by)
        REFERENCES public.memberships (tenant_id, user_id),
    CONSTRAINT ck_api_keys_name CHECK (char_length(btrim(name)) BETWEEN 1 AND 100),
    CONSTRAINT ck_api_keys_prefix CHECK (prefix ~ '^[A-Za-z0-9]{12}$'),
    CONSTRAINT ck_api_keys_hash_length CHECK (octet_length(key_hash) = 32),
    CONSTRAINT ck_api_keys_expiry CHECK (expires_at IS NULL OR expires_at > created_at)
);
CREATE INDEX ix_api_keys_tenant_id ON public.api_keys (tenant_id);

CREATE TRIGGER trg_tenants_updated_at BEFORE UPDATE ON public.tenants
    FOR EACH ROW EXECUTE FUNCTION public.nexus_set_updated_at();
CREATE TRIGGER trg_users_updated_at BEFORE UPDATE ON public.users
    FOR EACH ROW EXECUTE FUNCTION public.nexus_set_updated_at();
CREATE TRIGGER trg_memberships_updated_at BEFORE UPDATE ON public.memberships
    FOR EACH ROW EXECUTE FUNCTION public.nexus_set_updated_at();
CREATE TRIGGER trg_memberships_role_tenant BEFORE INSERT OR UPDATE OF role_id, tenant_id
    ON public.memberships FOR EACH ROW EXECUTE FUNCTION public.nexus_check_role_tenant();
CREATE TRIGGER trg_invitations_role_tenant BEFORE INSERT OR UPDATE OF role_id, tenant_id
    ON public.invitations FOR EACH ROW EXECUTE FUNCTION public.nexus_check_role_tenant();
CREATE TRIGGER trg_api_keys_role BEFORE INSERT OR UPDATE OF role_id, tenant_id
    ON public.api_keys FOR EACH ROW EXECUTE FUNCTION public.nexus_check_api_key_role();
"""

# Row-level security (plan §18.5). Separate per-command policies: pre-auth clauses appear only in
# FOR SELECT policies; write policies are strictly tenant- (or self-) scoped.
_RLS_DDL = """
ALTER TABLE public.tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.tenants FORCE ROW LEVEL SECURITY;
CREATE POLICY tenants_select ON public.tenants FOR SELECT USING (
    id = nexus_ctx_tenant()
    OR EXISTS (
        SELECT 1 FROM public.memberships AS m
        WHERE m.tenant_id = tenants.id AND m.status = 'active'
          AND (m.user_id = nexus_ctx_user() OR m.user_id = nexus_preauth_uuid('user_id'))
    )
);
CREATE POLICY tenants_insert ON public.tenants FOR INSERT WITH CHECK (id = nexus_ctx_tenant());
CREATE POLICY tenants_update ON public.tenants FOR UPDATE
    USING (id = nexus_ctx_tenant()) WITH CHECK (id = nexus_ctx_tenant());

ALTER TABLE public.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.users FORCE ROW LEVEL SECURITY;
CREATE POLICY users_select ON public.users FOR SELECT USING (
    id = nexus_ctx_user()
    OR EXISTS (
        SELECT 1 FROM public.memberships AS m
        WHERE m.user_id = users.id AND m.tenant_id = nexus_ctx_tenant()
    )
    OR email = nexus_preauth_text('email')::citext
    OR id = nexus_preauth_uuid('user_id')
);
CREATE POLICY users_insert ON public.users FOR INSERT WITH CHECK (id = nexus_ctx_user());
CREATE POLICY users_update ON public.users FOR UPDATE
    USING (id = nexus_ctx_user()) WITH CHECK (id = nexus_ctx_user());

ALTER TABLE public.roles ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.roles FORCE ROW LEVEL SECURITY;
CREATE POLICY roles_select ON public.roles FOR SELECT
    USING (tenant_id IS NULL OR tenant_id = nexus_ctx_tenant());
-- Migrations (and only the migration role) maintain the role catalog. nexus_app has no write
-- grants on roles at all; as table owner nexus_owner could already disable FORCE, so this policy
-- adds no capability it lacked.
CREATE POLICY roles_migration_manage ON public.roles FOR ALL TO nexus_owner
    USING (true) WITH CHECK (true);

ALTER TABLE public.role_permissions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.role_permissions FORCE ROW LEVEL SECURITY;
CREATE POLICY role_permissions_select ON public.role_permissions FOR SELECT USING (
    EXISTS (SELECT 1 FROM public.roles AS r WHERE r.id = role_permissions.role_id)
);
CREATE POLICY role_permissions_migration_manage ON public.role_permissions FOR ALL
    TO nexus_owner USING (true) WITH CHECK (true);

ALTER TABLE public.memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.memberships FORCE ROW LEVEL SECURITY;
CREATE POLICY memberships_select ON public.memberships FOR SELECT USING (
    tenant_id = nexus_ctx_tenant()
    OR user_id = nexus_ctx_user()
    OR (status = 'active' AND user_id = nexus_preauth_uuid('user_id'))
);
CREATE POLICY memberships_insert ON public.memberships FOR INSERT
    WITH CHECK (tenant_id = nexus_ctx_tenant());
CREATE POLICY memberships_update ON public.memberships FOR UPDATE
    USING (tenant_id = nexus_ctx_tenant()) WITH CHECK (tenant_id = nexus_ctx_tenant());

ALTER TABLE public.auth_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.auth_sessions FORCE ROW LEVEL SECURITY;
CREATE POLICY auth_sessions_select ON public.auth_sessions FOR SELECT
    USING (tenant_id = nexus_ctx_tenant() OR user_id = nexus_ctx_user());
CREATE POLICY auth_sessions_insert ON public.auth_sessions FOR INSERT
    WITH CHECK (tenant_id = nexus_ctx_tenant() AND user_id = nexus_ctx_user());
CREATE POLICY auth_sessions_update ON public.auth_sessions FOR UPDATE
    USING (tenant_id = nexus_ctx_tenant() OR user_id = nexus_ctx_user())
    WITH CHECK (tenant_id = nexus_ctx_tenant() OR user_id = nexus_ctx_user());

ALTER TABLE public.refresh_tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.refresh_tokens FORCE ROW LEVEL SECURITY;
CREATE POLICY refresh_tokens_select ON public.refresh_tokens FOR SELECT USING (
    tenant_id = nexus_ctx_tenant()
    OR token_hash = nexus_preauth_sha256('refresh_token_hash')
);
CREATE POLICY refresh_tokens_insert ON public.refresh_tokens FOR INSERT
    WITH CHECK (tenant_id = nexus_ctx_tenant());
CREATE POLICY refresh_tokens_update ON public.refresh_tokens FOR UPDATE
    USING (tenant_id = nexus_ctx_tenant()) WITH CHECK (tenant_id = nexus_ctx_tenant());

ALTER TABLE public.invitations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.invitations FORCE ROW LEVEL SECURITY;
CREATE POLICY invitations_select ON public.invitations FOR SELECT USING (
    tenant_id = nexus_ctx_tenant()
    OR token_hash = nexus_preauth_sha256('invitation_token_hash')
);
CREATE POLICY invitations_insert ON public.invitations FOR INSERT
    WITH CHECK (tenant_id = nexus_ctx_tenant());
CREATE POLICY invitations_update ON public.invitations FOR UPDATE
    USING (tenant_id = nexus_ctx_tenant()) WITH CHECK (tenant_id = nexus_ctx_tenant());

ALTER TABLE public.api_keys ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.api_keys FORCE ROW LEVEL SECURITY;
CREATE POLICY api_keys_select ON public.api_keys FOR SELECT USING (
    tenant_id = nexus_ctx_tenant()
    OR prefix = nexus_preauth_text('api_key_prefix')
);
CREATE POLICY api_keys_insert ON public.api_keys FOR INSERT
    WITH CHECK (tenant_id = nexus_ctx_tenant());
CREATE POLICY api_keys_update ON public.api_keys FOR UPDATE
    USING (tenant_id = nexus_ctx_tenant()) WITH CHECK (tenant_id = nexus_ctx_tenant());
"""

# Least privilege. bootstrap.sql's default privileges grant table-wide DML to nexus_app on every
# new table; replace that with SELECT + column-level writes on mutable columns only.
_GRANTS_DDL = """
REVOKE ALL ON public.tenants, public.users, public.roles, public.role_permissions,
    public.memberships, public.auth_sessions, public.refresh_tokens, public.invitations,
    public.api_keys FROM nexus_app, PUBLIC;

GRANT SELECT ON public.tenants, public.users, public.roles, public.role_permissions,
    public.memberships, public.auth_sessions, public.refresh_tokens, public.invitations,
    public.api_keys TO nexus_app;

-- plan, status (suspension) and slug are platform-controlled: not writable by the app.
GRANT INSERT (id, slug, name, settings, created_at, updated_at) ON public.tenants TO nexus_app;
GRANT UPDATE (name, settings) ON public.tenants TO nexus_app;

-- is_platform_admin and status are never writable by the app (no self-escalation/re-enabling).
GRANT INSERT (id, email, password_hash, full_name, created_at, updated_at)
    ON public.users TO nexus_app;
GRANT UPDATE (password_hash, full_name, last_login_at) ON public.users TO nexus_app;

-- tenant_id/user_id are immutable once a membership exists.
GRANT INSERT (id, tenant_id, user_id, role_id, status, created_at, updated_at)
    ON public.memberships TO nexus_app;
GRANT UPDATE (role_id, status, last_accessed_at) ON public.memberships TO nexus_app;

GRANT INSERT (id, tenant_id, user_id, created_at, last_used_at, expires_at, ip, user_agent)
    ON public.auth_sessions TO nexus_app;
GRANT UPDATE (last_used_at, revoked_at, revoked_reason) ON public.auth_sessions TO nexus_app;

GRANT INSERT (id, tenant_id, session_id, token_hash, expires_at, created_at)
    ON public.refresh_tokens TO nexus_app;
GRANT UPDATE (used_at, replaced_by) ON public.refresh_tokens TO nexus_app;

GRANT INSERT (id, tenant_id, email, role_id, token_hash, invited_by, expires_at, created_at)
    ON public.invitations TO nexus_app;
GRANT UPDATE (accepted_at, accepted_by, revoked_at) ON public.invitations TO nexus_app;

GRANT INSERT (id, tenant_id, name, prefix, key_hash, role_id, created_by, expires_at, created_at)
    ON public.api_keys TO nexus_app;
GRANT UPDATE (last_used_at, revoked_at) ON public.api_keys TO nexus_app;
"""

# System roles and permissions (plan §18.4a). Fixed ids keep the seed idempotent and referenceable.
# Re-running the function converges the catalog: upserts roles, adds missing permissions and
# removes permissions no longer in the matrix (system roles only).
_SEED_FUNCTION = """
CREATE FUNCTION public.nexus_seed_system_roles() RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
DECLARE
    spec jsonb := '[
      {"id": "00000000-0000-7000-8000-000000000101", "name": "owner", "rank": 100,
       "description": "Full control of the organization, including ownership transfer.",
       "permissions": ["tenant:read", "tenant:update", "tenant:transfer_ownership",
         "members:read", "members:manage", "roles:read", "apikeys:manage", "audit:read",
         "documents:read", "documents:write", "chat:use", "agents:read", "agents:run",
         "agents:manage", "approvals:decide", "tools:manage", "gateway:use",
         "gateway:configure", "evals:read", "evals:write", "billing:read",
         "observability:read"]},
      {"id": "00000000-0000-7000-8000-000000000102", "name": "admin", "rank": 80,
       "description": "Administers the organization except ownership transfer.",
       "permissions": ["tenant:read", "tenant:update", "members:read", "members:manage",
         "roles:read", "apikeys:manage", "audit:read", "documents:read", "documents:write",
         "chat:use", "agents:read", "agents:run", "agents:manage", "approvals:decide",
         "tools:manage", "gateway:use", "gateway:configure", "evals:read", "evals:write",
         "billing:read", "observability:read"]},
      {"id": "00000000-0000-7000-8000-000000000103", "name": "developer", "rank": 60,
       "description": "Builds and operates agents, tools, gateway settings and API keys.",
       "permissions": ["tenant:read", "members:read", "roles:read", "apikeys:manage",
         "documents:read", "documents:write", "chat:use", "agents:read", "agents:run",
         "agents:manage", "tools:manage", "gateway:use", "gateway:configure", "evals:read",
         "evals:write", "observability:read"]},
      {"id": "00000000-0000-7000-8000-000000000104", "name": "member", "rank": 40,
       "description": "Uses documents, chat and agents.",
       "permissions": ["tenant:read", "members:read", "roles:read", "documents:read",
         "documents:write", "chat:use", "agents:read", "agents:run", "gateway:use",
         "evals:read"]},
      {"id": "00000000-0000-7000-8000-000000000105", "name": "approver", "rank": 30,
       "description": "Reviews and decides human-in-the-loop approvals; otherwise read-only.",
       "permissions": ["tenant:read", "members:read", "roles:read", "documents:read",
         "chat:use", "agents:read", "approvals:decide"]},
      {"id": "00000000-0000-7000-8000-000000000106", "name": "viewer", "rank": 10,
       "description": "Read-only access.",
       "permissions": ["tenant:read", "members:read", "roles:read", "documents:read",
         "chat:use", "agents:read"]}
    ]'::jsonb;
    item jsonb;
    role_uuid uuid;
BEGIN
    FOR item IN SELECT value FROM jsonb_array_elements(spec) LOOP
        INSERT INTO public.roles AS r (id, tenant_id, name, description, rank)
        VALUES ((item->>'id')::uuid, NULL, item->>'name', item->>'description',
                (item->>'rank')::smallint)
        ON CONFLICT ON CONSTRAINT uq_roles_tenant_id_name DO UPDATE
            SET description = EXCLUDED.description, rank = EXCLUDED.rank
        RETURNING r.id INTO role_uuid;

        DELETE FROM public.role_permissions AS rp
        WHERE rp.role_id = role_uuid
          AND rp.permission NOT IN (SELECT jsonb_array_elements_text(item->'permissions'));

        INSERT INTO public.role_permissions (role_id, permission)
        SELECT role_uuid, p FROM jsonb_array_elements_text(item->'permissions') AS p
        ON CONFLICT DO NOTHING;
    END LOOP;
END
$fn$;

-- Default privileges would grant EXECUTE to nexus_app; the catalog is migration-owned.
REVOKE EXECUTE ON FUNCTION public.nexus_seed_system_roles() FROM PUBLIC, nexus_app;
SELECT public.nexus_seed_system_roles();
"""


def _statements(sql: str) -> list[str]:
    """Split a DDL script into single statements (asyncpg executes one statement per call).

    A statement ends at a line ending in ';' outside a $fn$ ... $fn$ function body.
    """
    statements: list[str] = []
    current: list[str] = []
    in_body = False
    for line in sql.splitlines():
        if not current and not line.strip():
            continue
        current.append(line)
        if line.count("$fn$") % 2 == 1:
            in_body = not in_body
        if not in_body and line.rstrip().endswith(";"):
            statements.append("\n".join(current).strip())
            current = []
    if current and "\n".join(current).strip():
        raise ValueError("unterminated SQL statement in migration script")
    return statements


def upgrade() -> None:
    for script in (_HELPER_FUNCTIONS, _TABLES_DDL, _RLS_DDL, _GRANTS_DDL, _SEED_FUNCTION):
        for statement in _statements(script):
            op.execute(statement)


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS public.{table} CASCADE")
    for function in (
        "nexus_seed_system_roles()",
        "nexus_check_api_key_role()",
        "nexus_check_role_tenant()",
        "nexus_set_updated_at()",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS public.{function}")
