"""LLM gateway foundation: catalog, budgets and PostgreSQL-authoritative admission (M2 step 1).

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-22

Design: ADR-0020 (budgets and accounting, architecture B1), ADR-0019 (gateway), ADR-0021
(provider credentials). Migrations 0001-0010 are untouched; ``audit_log`` and ``tenants`` gain
only additive grants and policies for the new roles.

**Architecture B1.** PostgreSQL is the only budget authority. Inserting an ``llm_attempts`` row
*is* the admission: a trigger derives every applicable counter from database state, computes the
reservation from the active catalog, checks headroom under row locks and reserves, all in the
caller's transaction. The provider is called only after that transaction commits. Settlement
(``llm_attempt_outcomes``) adjusts the same counters by ``cost - reserved``. No Redis is involved.

**Roles** (created by ``deploy/postgres/bootstrap.sql``, which must be re-run before this
migration; the preflight below refuses otherwise):

* ``nexus_ledger``: NOLOGIN. Owns the SECURITY DEFINER functions; the only role that can write
  ``budget_counters``. Nobody can log in as it; only ``nexus_owner`` may ``SET ROLE`` to it.
* ``nexus_recon``: the reconciler's login role. Cross-tenant reads of the ledger, expiry outcomes,
  due-row leases, the freeze function and allowlisted audit events (trusted service, ADR-0020).

**Global lock order (L1-L9)**, followed by every path here:
L1 advisory F (742001, 0), L2 advisory T(tenant) (742002, hashtext(tenant)), L3 activation rows,
L4 budgets rows, L5 budget_counters ordered by (lock_rank, counter_key) with creation counting as
acquisition, L6 llm_attempts row, L7 llm_attempt_outcomes row, L8 llm_attempt_due row, L9 audit.
Transaction-level advisory locks only.

**Money.** Integer nano-USD (``*_units``) in ``bigint``. Catalog prices are integer pico-USD per
token (1,000 pUSD = 1 nUSD). Amounts are rounded up once per attempt:
``(pusd + 999) / 1000``.

**Error codes** raised to the application:
NXB01 budget_exceeded (429), NXB02 budget_frozen (503), NXG01 no active catalog,
NXG02 deployment not in the active catalog, NXG03 no active platform budget,
NXG10 provider result after expiry, NXG11 expiry recorded before the deadline,
NXG30 unknown budget counter.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MAX_UNITS = "4000000000000000000"  # aggregate bound, about $4 billion in nano-USD

# ---------------------------------------------------------------------------------- preflight

_PREFLIGHT = """
DO $pre$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'nexus_ledger')
       OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'nexus_recon') THEN
        RAISE EXCEPTION 'M2 roles missing: re-run deploy/postgres/bootstrap.sql before 0011';
    END IF;
    IF NOT pg_catalog.pg_has_role(current_user, 'nexus_ledger', 'SET') THEN
        RAISE EXCEPTION 'nexus_owner cannot SET ROLE nexus_ledger: re-run bootstrap.sql';
    END IF;
    IF NOT pg_catalog.has_schema_privilege('nexus_ledger', 'public', 'USAGE')
       OR NOT pg_catalog.has_schema_privilege('nexus_recon', 'public', 'USAGE')
       OR NOT pg_catalog.has_database_privilege('nexus_recon', current_database(), 'CONNECT')
    THEN
        RAISE EXCEPTION 'M2 role grants missing in this database: re-run bootstrap.sql';
    END IF;
END
$pre$
"""

# ------------------------------------------------------------------------------------- tables

_ID_RE = "'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'"

_TABLES = [
    f"""
    CREATE TABLE public.catalog_versions (
        version_id  text PRIMARY KEY CHECK (version_id ~ {_ID_RE}),
        checksum    bytea NOT NULL CHECK (octet_length(checksum) = 32),
        loaded_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
        loaded_by   text NOT NULL DEFAULT current_user CHECK (char_length(loaded_by) <= 128)
    )
    """,
    f"""
    CREATE TABLE public.catalog_deployments (
        version_id            text NOT NULL REFERENCES public.catalog_versions (version_id),
        deployment_id         text NOT NULL CHECK (deployment_id ~ {_ID_RE}),
        alias                 text NOT NULL CHECK (alias ~ '^[a-z][a-z0-9-]{{0,63}}$'),
        priority              smallint NOT NULL CHECK (priority BETWEEN 0 AND 99),
        provider              text NOT NULL CHECK (provider ~ '^[a-z][a-z0-9_]{{0,31}}$'),
        model                 text NOT NULL CHECK (char_length(model) BETWEEN 1 AND 200),
        capabilities          jsonb NOT NULL DEFAULT '{{}}'::jsonb
            CHECK (jsonb_typeof(capabilities) = 'object'
                   AND octet_length(capabilities::text) <= 4096),
        pinned_params         jsonb NOT NULL DEFAULT '{{}}'::jsonb
            CHECK (jsonb_typeof(pinned_params) = 'object'
                   AND octet_length(pinned_params::text) <= 4096),
        context_window        integer NOT NULL CHECK (context_window BETWEEN 2 AND 10000000),
        max_output_tokens     integer NOT NULL CHECK (max_output_tokens BETWEEN 1 AND 10000000),
        price_in_pusd         bigint NOT NULL CHECK (price_in_pusd BETWEEN 1 AND 1000000000),
        price_cached_in_pusd  bigint NOT NULL CHECK (price_cached_in_pusd >= 0),
        price_out_pusd        bigint NOT NULL CHECK (price_out_pusd BETWEEN 1 AND 1000000000),
        CONSTRAINT pk_catalog_deployments PRIMARY KEY (version_id, deployment_id),
        CONSTRAINT uq_catalog_deployments_alias_priority UNIQUE (version_id, alias, priority),
        -- The reservation needs input room: cw - max_out > 0.
        CONSTRAINT ck_catalog_deployments_output CHECK (max_output_tokens < context_window),
        -- Cached reads never cost more than plain input, so plain input is the input maximum.
        CONSTRAINT ck_catalog_deployments_cached CHECK (price_cached_in_pusd <= price_in_pusd)
    )
    """,
    """
    CREATE TABLE public.catalog_active (
        id            smallint PRIMARY KEY CHECK (id = 1),
        version_id    text NOT NULL REFERENCES public.catalog_versions (version_id),
        activated_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
        activated_by  text NOT NULL DEFAULT current_user CHECK (char_length(activated_by) <= 128)
    )
    """,
    f"""
    CREATE TABLE public.platform_budget_versions (
        version_id           text PRIMARY KEY CHECK (version_id ~ {_ID_RE}),
        daily_limit_units    bigint NOT NULL CHECK (daily_limit_units BETWEEN 1 AND {_MAX_UNITS}),
        monthly_limit_units  bigint NOT NULL
            CHECK (monthly_limit_units BETWEEN 1 AND {_MAX_UNITS}),
        loaded_at            timestamptz NOT NULL DEFAULT clock_timestamp(),
        loaded_by            text NOT NULL DEFAULT current_user
            CHECK (char_length(loaded_by) <= 128)
    )
    """,
    """
    CREATE TABLE public.platform_budget_active (
        id            smallint PRIMARY KEY CHECK (id = 1),
        version_id    text NOT NULL REFERENCES public.platform_budget_versions (version_id),
        activated_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
        activated_by  text NOT NULL DEFAULT current_user CHECK (char_length(activated_by) <= 128)
    )
    """,
    f"""
    CREATE TABLE public.budgets (
        id           uuid PRIMARY KEY,
        tenant_id    uuid NOT NULL REFERENCES public.tenants (id),
        scope_kind   text NOT NULL CHECK (scope_kind IN ('tenant', 'api_key')),
        api_key_id   uuid NULL,
        period       text NOT NULL CHECK (period IN ('day', 'month')),
        limit_units  bigint NOT NULL CHECK (limit_units BETWEEN 1 AND {_MAX_UNITS}),
        enabled      boolean NOT NULL DEFAULT true,
        created_at   timestamptz NOT NULL DEFAULT now(),
        created_by   uuid NULL,
        updated_at   timestamptz NOT NULL DEFAULT now(),
        updated_by   uuid NULL,
        CONSTRAINT ck_budgets_scope CHECK ((scope_kind = 'api_key') = (api_key_id IS NOT NULL)),
        CONSTRAINT uq_budgets_tenant_id_id UNIQUE (tenant_id, id),
        CONSTRAINT uq_budgets_scope_period
            UNIQUE NULLS NOT DISTINCT (tenant_id, scope_kind, api_key_id, period),
        CONSTRAINT fk_budgets_api_key FOREIGN KEY (tenant_id, api_key_id)
            REFERENCES public.api_keys (tenant_id, id)
    )
    """,
    # Counters reference only budgets (lock rule R5): no FK to tenants or api_keys.
    f"""
    CREATE TABLE public.budget_counters (
        counter_key  text PRIMARY KEY,
        scope_kind   text NOT NULL CHECK (scope_kind IN ('platform', 'tenant', 'api_key')),
        tenant_id    uuid NULL,
        api_key_id   uuid NULL,
        budget_id    uuid NULL,
        period       text NOT NULL CHECK (period IN ('day', 'month')),
        window_id    text NOT NULL,
        lock_rank    smallint NOT NULL,
        limit_units  bigint NULL
            CHECK (limit_units IS NULL OR limit_units BETWEEN 1 AND {_MAX_UNITS}),
        total_units  bigint NOT NULL DEFAULT 0 CHECK (total_units BETWEEN 0 AND {_MAX_UNITS}),
        frozen       boolean NOT NULL DEFAULT false,
        frozen_at    timestamptz NULL,
        created_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
        updated_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
        CONSTRAINT ck_budget_counters_window CHECK (
            (period = 'day' AND window_id ~ '^d:[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$')
            OR (period = 'month' AND window_id ~ '^m:[0-9]{{4}}-[0-9]{{2}}$')
        ),
        CONSTRAINT ck_budget_counters_shape CHECK (
            (scope_kind = 'platform' AND tenant_id IS NULL AND api_key_id IS NULL
                AND budget_id IS NULL AND lock_rank = CASE period WHEN 'month' THEN 3 ELSE 4 END)
            OR (scope_kind = 'tenant' AND tenant_id IS NOT NULL AND api_key_id IS NULL
                AND budget_id IS NOT NULL AND lock_rank = 2)
            OR (scope_kind = 'api_key' AND tenant_id IS NOT NULL AND api_key_id IS NOT NULL
                AND budget_id IS NOT NULL AND lock_rank = 1)
        ),
        CONSTRAINT ck_budget_counters_key CHECK (
            counter_key = CASE scope_kind
                WHEN 'platform' THEN 'p:' || window_id
                WHEN 'tenant' THEN 't:' || tenant_id::text || ':' || budget_id::text
                    || ':' || window_id
                ELSE 'k:' || tenant_id::text || ':' || api_key_id::text || ':'
                    || budget_id::text || ':' || window_id
            END
        ),
        CONSTRAINT ck_budget_counters_frozen CHECK (frozen = (frozen_at IS NOT NULL)),
        CONSTRAINT fk_budget_counters_budget FOREIGN KEY (tenant_id, budget_id)
            REFERENCES public.budgets (tenant_id, id)
    )
    """,
    """
    CREATE TABLE public.llm_attempts (
        attempt_id               uuid PRIMARY KEY,
        tenant_id                uuid NOT NULL REFERENCES public.tenants (id),
        request_id               text NOT NULL CHECK (request_id ~ '^[A-Za-z0-9._-]{1,128}$'),
        attempt_no               smallint NOT NULL CHECK (attempt_no BETWEEN 1 AND 32),
        actor_type               text NOT NULL CHECK (actor_type IN ('user', 'api_key')),
        user_id                  uuid NULL REFERENCES public.users (id),
        api_key_id               uuid NULL,
        deployment_id            text NOT NULL,
        max_tokens_requested     integer NOT NULL
            CHECK (max_tokens_requested BETWEEN 1 AND 10000000),
        stream                   boolean NOT NULL,
        -- Set by nexus_llm_admit(); not insertable by any role.
        catalog_version          text NOT NULL,
        platform_budget_version  text NOT NULL
            REFERENCES public.platform_budget_versions (version_id),
        windows                  text[] NOT NULL,
        max_tokens_effective     integer NOT NULL CHECK (max_tokens_effective >= 1),
        reserved_units           bigint NOT NULL CHECK (reserved_units >= 0),
        counter_keys             text[] NOT NULL,
        expires_at               timestamptz NOT NULL,
        created_at               timestamptz NOT NULL,
        CONSTRAINT uq_llm_attempts_tenant_id_attempt_id UNIQUE (tenant_id, attempt_id),
        CONSTRAINT uq_llm_attempts_request UNIQUE (tenant_id, request_id, attempt_no),
        CONSTRAINT ck_llm_attempts_principal CHECK (
            (actor_type = 'user' AND user_id IS NOT NULL AND api_key_id IS NULL)
            OR (actor_type = 'api_key' AND api_key_id IS NOT NULL AND user_id IS NULL)
        ),
        CONSTRAINT ck_llm_attempts_expiry
            CHECK (expires_at > created_at AND expires_at <= created_at + interval '330 seconds'),
        CONSTRAINT fk_llm_attempts_deployment FOREIGN KEY (catalog_version, deployment_id)
            REFERENCES public.catalog_deployments (version_id, deployment_id),
        CONSTRAINT fk_llm_attempts_api_key FOREIGN KEY (tenant_id, api_key_id)
            REFERENCES public.api_keys (tenant_id, id)
    )
    """,
    "CREATE INDEX ix_llm_attempts_counter_keys ON public.llm_attempts USING gin (counter_keys)",
    "CREATE INDEX ix_llm_attempts_tenant_created ON public.llm_attempts (tenant_id, created_at)",
    """
    CREATE TABLE public.llm_attempt_outcomes (
        attempt_id           uuid PRIMARY KEY,
        tenant_id            uuid NOT NULL,
        kind                 text NOT NULL
            CHECK (kind IN ('provider_result', 'expired_unresolved')),
        status               text NOT NULL CHECK (status ~ '^[a-z][a-z0-9_]{0,31}$'),
        error_class          text NULL CHECK (error_class ~ '^[a-z][a-z0-9_]{0,63}$'),
        usage_source         text NOT NULL CHECK (usage_source IN
            ('provider_reported', 'reserved_maximum', 'not_sent', 'provider_rejected')),
        input_tokens         integer NULL CHECK (input_tokens BETWEEN 0 AND 10000000),
        cached_input_tokens  integer NULL CHECK (cached_input_tokens BETWEEN 0 AND 10000000),
        output_tokens        integer NULL CHECK (output_tokens BETWEEN 0 AND 10000000),
        provider_request_id  text NULL CHECK (provider_request_id ~ '^[A-Za-z0-9._:-]{1,128}$'),
        -- Set by nexus_llm_settle(); not insertable by any role.
        cost_units           bigint NOT NULL CHECK (cost_units >= 0),
        recorded_at          timestamptz NOT NULL,
        CONSTRAINT fk_llm_attempt_outcomes_attempt FOREIGN KEY (tenant_id, attempt_id)
            REFERENCES public.llm_attempts (tenant_id, attempt_id),
        -- Token columns: complete counts, all NULL (unknown), or all zero (never processed).
        CONSTRAINT ck_llm_attempt_outcomes_usage CHECK (
            (usage_source = 'provider_reported' AND input_tokens IS NOT NULL
                AND cached_input_tokens IS NOT NULL AND output_tokens IS NOT NULL)
            OR (usage_source = 'reserved_maximum' AND input_tokens IS NULL
                AND cached_input_tokens IS NULL AND output_tokens IS NULL)
            OR (usage_source IN ('not_sent', 'provider_rejected') AND input_tokens = 0
                AND cached_input_tokens = 0 AND output_tokens = 0 AND cost_units = 0)
        ),
        CONSTRAINT ck_llm_attempt_outcomes_kind
            CHECK (kind = 'provider_result' OR usage_source = 'reserved_maximum')
    )
    """,
    """
    CREATE TABLE public.llm_attempt_due (
        attempt_id     uuid PRIMARY KEY,
        tenant_id      uuid NOT NULL,
        due_at         timestamptz NOT NULL,
        claimed_until  timestamptz NULL,
        claim_count    integer NOT NULL DEFAULT 0 CHECK (claim_count >= 0),
        stuck_at       timestamptz NULL,
        resolved_at    timestamptz NULL,
        CONSTRAINT fk_llm_attempt_due_attempt FOREIGN KEY (tenant_id, attempt_id)
            REFERENCES public.llm_attempts (tenant_id, attempt_id)
    )
    """,
    "CREATE INDEX ix_llm_attempt_due_open ON public.llm_attempt_due (due_at) "
    "WHERE resolved_at IS NULL",
]

_M2_TABLES = (
    "catalog_versions", "catalog_deployments", "catalog_active",
    "platform_budget_versions", "platform_budget_active", "budgets", "budget_counters",
    "llm_attempts", "llm_attempt_outcomes", "llm_attempt_due",
)  # fmt: skip

# --------------------------------------------------------------------------- row-level security

_CTX = "public.nexus_ctx_tenant()"

_POLICIES = [
    # Catalog and platform configuration: readable by the runtime roles that need them, loaded
    # and activated only by the migration role. Version rows are immutable (trigger, below).
    *[
        stmt
        for table in ("catalog_versions", "catalog_deployments", "platform_budget_versions")
        for stmt in (
            f"CREATE POLICY {table}_select ON public.{table} FOR SELECT "
            "TO nexus_owner, nexus_app, nexus_ledger USING (true)",
            f"CREATE POLICY {table}_owner_insert ON public.{table} FOR INSERT "
            "TO nexus_owner WITH CHECK (true)",
        )
    ],
    *[
        stmt
        for table in ("catalog_active", "platform_budget_active")
        for stmt in (
            f"CREATE POLICY {table}_select ON public.{table} FOR SELECT "
            "TO nexus_owner, nexus_app, nexus_ledger USING (true)",
            f"CREATE POLICY {table}_owner_insert ON public.{table} FOR INSERT "
            "TO nexus_owner WITH CHECK (id = 1)",
            f"CREATE POLICY {table}_owner_update ON public.{table} FOR UPDATE "
            "TO nexus_owner USING (true) WITH CHECK (id = 1)",
        )
    ],
    # Budgets: tenant-scoped management by the runtime role; the ledger derives from all rows.
    f"CREATE POLICY budgets_app_select ON public.budgets FOR SELECT TO nexus_app "
    f"USING (tenant_id = {_CTX})",
    f"CREATE POLICY budgets_app_insert ON public.budgets FOR INSERT TO nexus_app "
    f"WITH CHECK (tenant_id = {_CTX})",
    f"CREATE POLICY budgets_app_update ON public.budgets FOR UPDATE TO nexus_app "
    f"USING (tenant_id = {_CTX}) WITH CHECK (tenant_id = {_CTX})",
    "CREATE POLICY budgets_ledger_select ON public.budgets FOR SELECT TO nexus_ledger USING (true)",
    # Counters: only nexus_ledger (definer code) writes. Tenants see their own, never platform.
    f"CREATE POLICY budget_counters_app_select ON public.budget_counters FOR SELECT TO nexus_app "
    f"USING (scope_kind <> 'platform' AND tenant_id = {_CTX})",
    "CREATE POLICY budget_counters_recon_select ON public.budget_counters FOR SELECT "
    "TO nexus_recon USING (true)",
    "CREATE POLICY budget_counters_ledger_select ON public.budget_counters FOR SELECT "
    "TO nexus_ledger USING (true)",
    "CREATE POLICY budget_counters_ledger_insert ON public.budget_counters FOR INSERT "
    "TO nexus_ledger WITH CHECK (true)",
    "CREATE POLICY budget_counters_ledger_update ON public.budget_counters FOR UPDATE "
    "TO nexus_ledger USING (true) WITH CHECK (true)",
    # Intents: the runtime role inserts for its own tenant and principal.
    f"""
    CREATE POLICY llm_attempts_app_insert ON public.llm_attempts FOR INSERT TO nexus_app
    WITH CHECK (
        tenant_id = {_CTX}
        AND (   (actor_type = 'user' AND user_id = public.nexus_ctx_user())
             OR (actor_type = 'api_key' AND public.nexus_ctx_user() IS NULL))
    )
    """,
    f"CREATE POLICY llm_attempts_app_select ON public.llm_attempts FOR SELECT TO nexus_app "
    f"USING (tenant_id = {_CTX})",
    "CREATE POLICY llm_attempts_recon_select ON public.llm_attempts FOR SELECT "
    "TO nexus_recon USING (true)",
    "CREATE POLICY llm_attempts_ledger_select ON public.llm_attempts FOR SELECT "
    "TO nexus_ledger USING (true)",
    # The ledger needs SELECT ... FOR UPDATE (R3 serialization). That requires an UPDATE policy;
    # WITH CHECK (false) makes every real UPDATE fail. The immutability trigger also rejects it.
    "CREATE POLICY llm_attempts_ledger_lock ON public.llm_attempts FOR UPDATE "
    "TO nexus_ledger USING (true) WITH CHECK (false)",
    # Outcomes: role rules live here (evaluated as the caller), not in the definer trigger.
    f"CREATE POLICY llm_attempt_outcomes_app_insert ON public.llm_attempt_outcomes FOR INSERT "
    f"TO nexus_app WITH CHECK (tenant_id = {_CTX} AND kind = 'provider_result')",
    f"CREATE POLICY llm_attempt_outcomes_app_select ON public.llm_attempt_outcomes FOR SELECT "
    f"TO nexus_app USING (tenant_id = {_CTX})",
    f"CREATE POLICY llm_attempt_outcomes_recon_insert ON public.llm_attempt_outcomes FOR INSERT "
    f"TO nexus_recon WITH CHECK (tenant_id = {_CTX} AND kind = 'expired_unresolved' "
    "AND usage_source = 'reserved_maximum')",
    "CREATE POLICY llm_attempt_outcomes_recon_select ON public.llm_attempt_outcomes FOR SELECT "
    "TO nexus_recon USING (true)",
    "CREATE POLICY llm_attempt_outcomes_ledger_select ON public.llm_attempt_outcomes FOR SELECT "
    "TO nexus_ledger USING (true)",
    # Due registry: the reconciler leases open rows; the ledger creates and resolves them.
    "CREATE POLICY llm_attempt_due_recon_select ON public.llm_attempt_due FOR SELECT "
    "TO nexus_recon USING (true)",
    "CREATE POLICY llm_attempt_due_recon_update ON public.llm_attempt_due FOR UPDATE "
    "TO nexus_recon USING (resolved_at IS NULL) WITH CHECK (resolved_at IS NULL)",
    "CREATE POLICY llm_attempt_due_ledger_select ON public.llm_attempt_due FOR SELECT "
    "TO nexus_ledger USING (true)",
    "CREATE POLICY llm_attempt_due_ledger_insert ON public.llm_attempt_due FOR INSERT "
    "TO nexus_ledger WITH CHECK (true)",
    "CREATE POLICY llm_attempt_due_ledger_update ON public.llm_attempt_due FOR UPDATE "
    "TO nexus_ledger USING (true) WITH CHECK (true)",
]

# ------------------------------------------------------------------------------------ functions
# Every function: plpgsql, fixed search_path with pg_temp last, schema-qualified names, no dynamic
# SQL. DEFINER functions are re-owned by nexus_ledger below and check their trigger context.

_DEFINER = "LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
_INVOKER = "LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp"

_LOCK_F_SHARED = "PERFORM pg_catalog.pg_advisory_xact_lock_shared(742001, 0);"


def _lock_t_shared(tenant: str) -> str:
    return (
        "PERFORM pg_catalog.pg_advisory_xact_lock_shared("
        f"742002, pg_catalog.hashtext({tenant}::text));"
    )


def _guard(table: str, ops: str, when: str, level: str) -> str:
    return f"""
    IF TG_RELID <> '{table}'::regclass OR TG_OP NOT IN ({ops})
       OR TG_WHEN <> '{when}' OR TG_LEVEL <> '{level}' THEN
        RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
    END IF;"""


_ADMIT = f"""
CREATE FUNCTION public.nexus_llm_admit() RETURNS trigger
{_DEFINER} AS $fn$
DECLARE
    v_catalog   text;
    d           public.catalog_deployments%ROWTYPE;
    v_platform  text;
    v_p_day     bigint;
    v_p_month   bigint;
    v_now       timestamptz;
    v_day       text;
    v_month     text;
    v_max_out   integer;
    v_rpusd     bigint;
    v_reserved  bigint;
    k           record;
    c           record;
    v_keys      text[] := '{{}}';
BEGIN
    {_guard("public.llm_attempts", "'INSERT'", "BEFORE", "ROW")}
    -- G2-4: refuse a foreign tenant before touching anything (BEFORE runs ahead of RLS checks).
    IF NEW.tenant_id IS NULL OR NEW.tenant_id IS DISTINCT FROM public.nexus_ctx_tenant() THEN
        RAISE EXCEPTION 'attempt tenant does not match the tenant context'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- L1, L2
    {_LOCK_F_SHARED}
    {_lock_t_shared("NEW.tenant_id")}

    SELECT a.version_id INTO v_catalog FROM public.catalog_active AS a WHERE a.id = 1;
    IF v_catalog IS NULL THEN
        RAISE EXCEPTION 'no active model catalog' USING ERRCODE = 'NXG01';
    END IF;
    SELECT cd.* INTO d FROM public.catalog_deployments AS cd
     WHERE cd.version_id = v_catalog AND cd.deployment_id = NEW.deployment_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'deployment is not in the active catalog' USING ERRCODE = 'NXG02';
    END IF;
    SELECT pv.version_id, pv.daily_limit_units, pv.monthly_limit_units
      INTO v_platform, v_p_day, v_p_month
      FROM public.platform_budget_active AS pa
      JOIN public.platform_budget_versions AS pv ON pv.version_id = pa.version_id
     WHERE pa.id = 1;
    IF v_platform IS NULL THEN
        RAISE EXCEPTION 'no active platform budget' USING ERRCODE = 'NXG03';
    END IF;

    v_now := pg_catalog.clock_timestamp();
    v_day := 'd:' || pg_catalog.to_char(v_now AT TIME ZONE 'UTC', 'YYYY-MM-DD');
    v_month := 'm:' || pg_catalog.to_char(v_now AT TIME ZONE 'UTC', 'YYYY-MM');

    -- Hard-mode reservation (C2): max(cw * p_in, (cw - o) * p_in + o * p_out) pUSD, rounded up.
    v_max_out := LEAST(NEW.max_tokens_requested, d.max_output_tokens);
    v_rpusd := GREATEST(
        d.context_window::bigint * d.price_in_pusd,
        (d.context_window - v_max_out)::bigint * d.price_in_pusd
            + v_max_out::bigint * d.price_out_pusd
    );
    v_reserved := (v_rpusd + 999) / 1000;

    -- L5: derive every applicable counter from database state, then create-and-lock each one in
    -- canonical (lock_rank, counter_key) order. Creation waits on a concurrent creator, so it
    -- counts as acquisition and follows the same order (G3-3).
    FOR k IN
        SELECT s.* FROM (
            SELECT 4::smallint AS lock_rank, 'p:' || v_day AS counter_key,
                   'platform'::text AS scope_kind, NULL::uuid AS api_key_id,
                   NULL::uuid AS budget_id, 'day'::text AS period, v_day AS window_id,
                   v_p_day AS limit_units
            UNION ALL
            SELECT 3::smallint, 'p:' || v_month, 'platform', NULL, NULL, 'month', v_month,
                   v_p_month
            UNION ALL
            SELECT 2::smallint,
                   't:' || b.tenant_id::text || ':' || b.id::text || ':' || w.window_id,
                   'tenant', NULL, b.id, b.period, w.window_id, b.limit_units
              FROM public.budgets AS b
              CROSS JOIN LATERAL (SELECT CASE b.period WHEN 'day' THEN v_day ELSE v_month END
                                  AS window_id) AS w
             WHERE b.tenant_id = NEW.tenant_id AND b.scope_kind = 'tenant' AND b.enabled
            UNION ALL
            SELECT 1::smallint,
                   'k:' || b.tenant_id::text || ':' || b.api_key_id::text || ':' || b.id::text
                       || ':' || w.window_id,
                   'api_key', b.api_key_id, b.id, b.period, w.window_id, b.limit_units
              FROM public.budgets AS b
              CROSS JOIN LATERAL (SELECT CASE b.period WHEN 'day' THEN v_day ELSE v_month END
                                  AS window_id) AS w
             WHERE NEW.api_key_id IS NOT NULL AND b.tenant_id = NEW.tenant_id
               AND b.scope_kind = 'api_key' AND b.api_key_id = NEW.api_key_id AND b.enabled
        ) AS s
        ORDER BY s.lock_rank, s.counter_key
    LOOP
        INSERT INTO public.budget_counters
            (counter_key, scope_kind, tenant_id, api_key_id, budget_id, period, window_id,
             lock_rank, limit_units)
        VALUES
            (k.counter_key, k.scope_kind,
             CASE WHEN k.scope_kind = 'platform' THEN NULL ELSE NEW.tenant_id END,
             k.api_key_id, k.budget_id, k.period, k.window_id, k.lock_rank, k.limit_units)
        ON CONFLICT (counter_key) DO NOTHING;
        SELECT bc.limit_units, bc.total_units, bc.frozen, bc.scope_kind, bc.period INTO c
          FROM public.budget_counters AS bc WHERE bc.counter_key = k.counter_key FOR UPDATE;
        IF c.frozen THEN
            RAISE EXCEPTION 'budget_frozen' USING ERRCODE = 'NXB02',
                DETAIL = pg_catalog.format('scope=%s period=%s', c.scope_kind, c.period);
        END IF;
        IF c.total_units + v_reserved > COALESCE(c.limit_units, {_MAX_UNITS})
           OR c.total_units + v_reserved > {_MAX_UNITS} THEN
            RAISE EXCEPTION 'budget_exceeded' USING ERRCODE = 'NXB01',
                DETAIL = pg_catalog.format('scope=%s period=%s', c.scope_kind, c.period);
        END IF;
        v_keys := v_keys || k.counter_key;
    END LOOP;

    UPDATE public.budget_counters
       SET total_units = total_units + v_reserved, updated_at = pg_catalog.clock_timestamp()
     WHERE counter_key = ANY (v_keys);

    NEW.catalog_version := v_catalog;
    NEW.platform_budget_version := v_platform;
    NEW.windows := ARRAY[v_day, v_month];
    NEW.max_tokens_effective := v_max_out;
    NEW.reserved_units := v_reserved;
    NEW.counter_keys := v_keys;
    NEW.created_at := v_now;
    -- Approved deadlines: 60 s request, 300 s stream; plus 5 s accounting grace and 5 s margin.
    NEW.expires_at := v_now
        + pg_catalog.make_interval(secs => CASE WHEN NEW.stream THEN 310 ELSE 70 END);
    RETURN NEW;
END
$fn$
"""  # noqa: S608 - fixed SQL fragments only, no external input

_DUE_ENQUEUE = f"""
CREATE FUNCTION public.nexus_llm_due_enqueue() RETURNS trigger
{_DEFINER} AS $fn$
BEGIN
    {_guard("public.llm_attempts", "'INSERT'", "AFTER", "ROW")}
    -- L8
    INSERT INTO public.llm_attempt_due (attempt_id, tenant_id, due_at)
    VALUES (NEW.attempt_id, NEW.tenant_id, NEW.expires_at);
    RETURN NULL;
END
$fn$
"""  # noqa: S608 - fixed SQL fragments only, no external input

_SETTLE = f"""
CREATE FUNCTION public.nexus_llm_settle() RETURNS trigger
{_DEFINER} AS $fn$
DECLARE
    v_keys   text[];
    v_key    text;
    a        record;
    d        record;
    v_now    timestamptz;
    v_cost   bigint;
BEGIN
    {_guard("public.llm_attempt_outcomes", "'INSERT'", "BEFORE", "ROW")}
    IF NEW.tenant_id IS NULL OR NEW.tenant_id IS DISTINCT FROM public.nexus_ctx_tenant() THEN
        RAISE EXCEPTION 'outcome tenant does not match the tenant context'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- L1, L2
    {_LOCK_F_SHARED}
    {_lock_t_shared("NEW.tenant_id")}
    SELECT la.counter_keys INTO v_keys FROM public.llm_attempts AS la
     WHERE la.attempt_id = NEW.attempt_id AND la.tenant_id = NEW.tenant_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'attempt not found' USING ERRCODE = 'foreign_key_violation';
    END IF;
    -- L5: counter_keys is stored in canonical order.
    FOREACH v_key IN ARRAY v_keys LOOP
        PERFORM 1 FROM public.budget_counters AS bc WHERE bc.counter_key = v_key FOR UPDATE;
    END LOOP;
    -- L6: R3 serialization. The clock is read only after this lock is held.
    SELECT la.* INTO a FROM public.llm_attempts AS la
     WHERE la.attempt_id = NEW.attempt_id FOR UPDATE;
    IF EXISTS (SELECT 1 FROM public.llm_attempt_outcomes AS o WHERE o.attempt_id = NEW.attempt_id)
    THEN
        RAISE EXCEPTION 'attempt already settled' USING ERRCODE = 'unique_violation';
    END IF;
    v_now := pg_catalog.clock_timestamp();
    IF NEW.kind = 'provider_result' AND v_now > a.expires_at THEN
        RAISE EXCEPTION 'attempt expired: provider result rejected' USING ERRCODE = 'NXG10';
    END IF;
    IF NEW.kind = 'expired_unresolved' AND v_now <= a.expires_at THEN
        RAISE EXCEPTION 'attempt has not expired' USING ERRCODE = 'NXG11';
    END IF;

    IF NEW.usage_source = 'provider_reported' THEN
        IF NEW.input_tokens IS NULL OR NEW.cached_input_tokens IS NULL
           OR NEW.output_tokens IS NULL THEN
            RAISE EXCEPTION 'provider_reported usage needs every token count'
                USING ERRCODE = 'check_violation';
        END IF;
        SELECT cd.price_in_pusd, cd.price_cached_in_pusd, cd.price_out_pusd INTO d
          FROM public.catalog_deployments AS cd
         WHERE cd.version_id = a.catalog_version AND cd.deployment_id = a.deployment_id;
        v_cost := (NEW.input_tokens::bigint * d.price_in_pusd
                   + NEW.cached_input_tokens::bigint * d.price_cached_in_pusd
                   + NEW.output_tokens::bigint * d.price_out_pusd + 999) / 1000;
    ELSIF NEW.usage_source = 'reserved_maximum' THEN
        -- Partial or unknown counts never price the attempt: the reservation is charged.
        v_cost := a.reserved_units;
    ELSE
        v_cost := 0;
    END IF;
    NEW.cost_units := v_cost;
    NEW.recorded_at := v_now;

    UPDATE public.budget_counters
       SET total_units = total_units + (v_cost - a.reserved_units),
           updated_at = pg_catalog.clock_timestamp()
     WHERE counter_key = ANY (v_keys);
    RETURN NEW;
END
$fn$
"""  # noqa: S608 - fixed SQL fragments only, no external input

_SETTLE_AFTER = f"""
CREATE FUNCTION public.nexus_llm_settle_after() RETURNS trigger
{_DEFINER} AS $fn$
DECLARE
    v_reserved bigint;
BEGIN
    {_guard("public.llm_attempt_outcomes", "'INSERT'", "AFTER", "ROW")}
    -- L8
    UPDATE public.llm_attempt_due SET resolved_at = NEW.recorded_at
     WHERE attempt_id = NEW.attempt_id AND resolved_at IS NULL;
    -- L9 (last): an overrun is evidence that a provider assumption broke (C7). Never clamped.
    IF NEW.usage_source = 'provider_reported' THEN
        SELECT la.reserved_units INTO v_reserved FROM public.llm_attempts AS la
         WHERE la.attempt_id = NEW.attempt_id;
        IF NEW.cost_units > v_reserved THEN
            INSERT INTO public.audit_log
                (id, tenant_id, actor_type, action, resource_type, resource_id, outcome, details)
            VALUES (pg_catalog.gen_random_uuid(), NEW.tenant_id, 'system',
                    'gateway.budget_overrun', 'llm_attempt', NEW.attempt_id::text, 'failure',
                    pg_catalog.jsonb_build_object('reserved_units', v_reserved,
                                                  'cost_units', NEW.cost_units));
        END IF;
    END IF;
    RETURN NULL;
END
$fn$
"""  # noqa: S608 - fixed SQL fragments only, no external input

_BUDGET_MUTATION_LOCK = f"""
CREATE FUNCTION public.nexus_budget_mutation_lock() RETURNS trigger
{_INVOKER} AS $fn$
DECLARE
    v_tenant uuid := public.nexus_ctx_tenant();
BEGIN
    {_guard("public.budgets", "'INSERT', 'UPDATE'", "BEFORE", "STATEMENT")}
    IF v_tenant IS NULL THEN
        RAISE EXCEPTION 'budget changes need a tenant context'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- L2 exclusive, before any budgets row is locked (G3-1).
    PERFORM pg_catalog.pg_advisory_xact_lock(742002, pg_catalog.hashtext(v_tenant::text));
    RETURN NULL;
END
$fn$
"""

_BUDGET_VALIDATE = f"""
CREATE FUNCTION public.nexus_budget_validate() RETURNS trigger
{_INVOKER} AS $fn$
DECLARE
    v_platform  bigint;
    v_tenant    bigint;
BEGIN
    {_guard("public.budgets", "'INSERT', 'UPDATE'", "BEFORE", "ROW")}
    IF NEW.tenant_id IS DISTINCT FROM public.nexus_ctx_tenant() THEN
        RAISE EXCEPTION 'budget tenant does not match the tenant context'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        NEW.updated_at := pg_catalog.now();
    END IF;
    IF NOT NEW.enabled THEN
        RETURN NEW;
    END IF;
    -- Tighten only: a tenant budget never exceeds the platform ceiling, and an API-key budget
    -- never exceeds the platform ceiling or its tenant's budget for the same period.
    SELECT CASE NEW.period WHEN 'day' THEN pv.daily_limit_units ELSE pv.monthly_limit_units END
      INTO v_platform
      FROM public.platform_budget_active AS pa
      JOIN public.platform_budget_versions AS pv ON pv.version_id = pa.version_id
     WHERE pa.id = 1;
    IF v_platform IS NULL THEN
        RAISE EXCEPTION 'no active platform budget' USING ERRCODE = 'NXG03';
    END IF;
    IF NEW.limit_units > v_platform THEN
        RAISE EXCEPTION 'budget exceeds the platform ceiling' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.scope_kind = 'api_key' THEN
        SELECT b.limit_units INTO v_tenant FROM public.budgets AS b
         WHERE b.tenant_id = NEW.tenant_id AND b.scope_kind = 'tenant'
           AND b.period = NEW.period AND b.enabled;
        IF v_tenant IS NOT NULL AND NEW.limit_units > v_tenant THEN
            RAISE EXCEPTION 'API-key budget exceeds the tenant budget'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$fn$
"""  # noqa: S608 - fixed SQL fragments only, no external input

_BUDGET_COUNTER_SYNC = f"""
CREATE FUNCTION public.nexus_budget_counter_sync() RETURNS trigger
{_DEFINER} AS $fn$
DECLARE
    v_now     timestamptz := pg_catalog.clock_timestamp();
    v_window  text;
    v_key     text;
BEGIN
    {_guard("public.budgets", "'INSERT', 'UPDATE'", "AFTER", "ROW")}
    IF NEW.tenant_id IS DISTINCT FROM public.nexus_ctx_tenant() THEN
        RAISE EXCEPTION 'budget tenant does not match the tenant context'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    v_window := CASE NEW.period
        WHEN 'day' THEN 'd:' || pg_catalog.to_char(v_now AT TIME ZONE 'UTC', 'YYYY-MM-DD')
        ELSE 'm:' || pg_catalog.to_char(v_now AT TIME ZONE 'UTC', 'YYYY-MM') END;
    v_key := CASE NEW.scope_kind
        WHEN 'tenant' THEN 't:' || NEW.tenant_id::text || ':' || NEW.id::text || ':' || v_window
        ELSE 'k:' || NEW.tenant_id::text || ':' || NEW.api_key_id::text || ':' || NEW.id::text
             || ':' || v_window END;
    -- L5: the current window's counter, if it exists; admission creates it otherwise.
    UPDATE public.budget_counters
       SET limit_units = CASE WHEN NEW.enabled THEN NEW.limit_units END,
           updated_at = pg_catalog.clock_timestamp()
     WHERE counter_key = v_key;
    RETURN NULL;
END
$fn$
"""  # noqa: S608 - fixed SQL fragments only, no external input

_CONFIG_ACTIVATION_LOCK = f"""
CREATE FUNCTION public.nexus_config_activation_lock() RETURNS trigger
{_INVOKER} AS $fn$
BEGIN
    IF TG_RELID NOT IN ('public.catalog_active'::regclass,
                        'public.platform_budget_active'::regclass)
       OR TG_OP NOT IN ('INSERT', 'UPDATE') OR TG_WHEN <> 'BEFORE' OR TG_LEVEL <> 'STATEMENT' THEN
        RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- L1 exclusive: no admission is mid-flight while the active configuration switches.
    PERFORM pg_catalog.pg_advisory_xact_lock(742001, 0);
    RETURN NULL;
END
$fn$
"""

_PLATFORM_LIMITS_SYNC = f"""
CREATE FUNCTION public.nexus_platform_limits_sync() RETURNS trigger
{_DEFINER} AS $fn$
DECLARE
    v_now    timestamptz := pg_catalog.clock_timestamp();
    v_daily  bigint;
    v_month  bigint;
BEGIN
    {_guard("public.platform_budget_active", "'INSERT', 'UPDATE'", "AFTER", "ROW")}
    SELECT pv.daily_limit_units, pv.monthly_limit_units INTO v_daily, v_month
      FROM public.platform_budget_versions AS pv WHERE pv.version_id = NEW.version_id;
    -- L5 in canonical order: platform month (rank 3), then platform day (rank 4).
    UPDATE public.budget_counters SET limit_units = v_month, updated_at = v_now
     WHERE counter_key = 'p:m:' || pg_catalog.to_char(v_now AT TIME ZONE 'UTC', 'YYYY-MM');
    UPDATE public.budget_counters SET limit_units = v_daily, updated_at = v_now
     WHERE counter_key = 'p:d:' || pg_catalog.to_char(v_now AT TIME ZONE 'UTC', 'YYYY-MM-DD');
    RETURN NULL;
END
$fn$
"""  # noqa: S608 - fixed SQL fragments only, no external input

_IMMUTABLE_ROW = f"""
CREATE FUNCTION public.nexus_immutable_row() RETURNS trigger
{_INVOKER} AS $fn$
BEGIN
    IF TG_OP NOT IN ('UPDATE', 'DELETE', 'TRUNCATE') OR TG_WHEN <> 'BEFORE' THEN
        RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
    END IF;
    RAISE EXCEPTION '% is append-only (% rejected)', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'insufficient_privilege';
END
$fn$
"""


def _counter_scope_check() -> str:
    return """
    SELECT bc.tenant_id, bc.scope_kind INTO v_tenant, v_scope
      FROM public.budget_counters AS bc WHERE bc.counter_key = p_counter_key;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown budget counter' USING ERRCODE = 'NXG30';
    END IF;
    -- Function-level validation (audit isolation): the counter must belong to the transaction's
    -- tenant context, and platform counters only to a context with no tenant at all.
    IF v_tenant IS DISTINCT FROM public.nexus_ctx_tenant()
       OR (v_scope = 'platform') <> (v_tenant IS NULL) THEN
        RAISE EXCEPTION 'counter scope does not match the tenant context'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(742001, 0);
    IF v_tenant IS NOT NULL THEN
        PERFORM pg_catalog.pg_advisory_xact_lock_shared(
            742002, pg_catalog.hashtext(v_tenant::text));
    END IF;"""


_FREEZE = f"""
CREATE FUNCTION public.nexus_freeze_counter(p_counter_key text) RETURNS text
{_DEFINER} AS $fn$
DECLARE
    v_tenant    uuid;
    v_scope     text;
    v_total     bigint;
    v_frozen    boolean;
    v_expected  numeric;
BEGIN
    {_counter_scope_check()}
    -- L5: while this row lock is held, no admission or settlement can change the counter or add
    -- ledger rows for it (both lock it first), so the recomputation below sees a stable state.
    SELECT bc.total_units, bc.frozen INTO v_total, v_frozen
      FROM public.budget_counters AS bc WHERE bc.counter_key = p_counter_key FOR UPDATE;
    IF v_frozen THEN
        RETURN 'already_frozen';
    END IF;
    SELECT COALESCE(sum(COALESCE(o.cost_units, a.reserved_units)), 0) INTO v_expected
      FROM public.llm_attempts AS a
      LEFT JOIN public.llm_attempt_outcomes AS o ON o.attempt_id = a.attempt_id
     WHERE a.counter_keys @> ARRAY[p_counter_key];
    IF v_expected <> v_total THEN
        UPDATE public.budget_counters
           SET frozen = true, frozen_at = pg_catalog.clock_timestamp(),
               updated_at = pg_catalog.clock_timestamp()
         WHERE counter_key = p_counter_key;
        INSERT INTO public.audit_log
            (id, tenant_id, actor_type, action, resource_type, resource_id, outcome, details)
        VALUES (pg_catalog.gen_random_uuid(), v_tenant, 'system',
                'gateway.budget_invariant_violation', 'budget_counter', p_counter_key, 'failure',
                pg_catalog.jsonb_build_object('total_units', v_total,
                                              'expected_units', v_expected));
        RETURN 'frozen';
    END IF;
    INSERT INTO public.audit_log
        (id, tenant_id, actor_type, action, resource_type, resource_id, outcome, details)
    VALUES (pg_catalog.gen_random_uuid(), v_tenant, 'system',
            'gateway.budget_invariant_unconfirmed', 'budget_counter', p_counter_key, 'success',
            pg_catalog.jsonb_build_object('total_units', v_total));
    RETURN 'unconfirmed';
END
$fn$
"""  # noqa: S608 - fixed SQL fragments only, no external input

_UNFREEZE = f"""
CREATE FUNCTION public.nexus_unfreeze_counter(p_counter_key text, p_operator_id uuid)
RETURNS text
{_DEFINER} AS $fn$
DECLARE
    v_tenant  uuid;
    v_scope   text;
    v_frozen  boolean;
BEGIN
    IF p_operator_id IS NULL THEN
        RAISE EXCEPTION 'operator id required' USING ERRCODE = 'insufficient_privilege';
    END IF;
    {_counter_scope_check()}
    SELECT bc.frozen INTO v_frozen
      FROM public.budget_counters AS bc WHERE bc.counter_key = p_counter_key FOR UPDATE;
    IF NOT v_frozen THEN
        RETURN 'not_frozen';
    END IF;
    UPDATE public.budget_counters
       SET frozen = false, frozen_at = NULL, updated_at = pg_catalog.clock_timestamp()
     WHERE counter_key = p_counter_key;
    INSERT INTO public.audit_log
        (id, tenant_id, actor_type, actor_id, action, resource_type, resource_id, outcome,
         details)
    VALUES (pg_catalog.gen_random_uuid(), v_tenant, 'operator', p_operator_id,
            'gateway.budget_unfrozen', 'budget_counter', p_counter_key, 'success', '{{}}'::jsonb);
    RETURN 'unfrozen';
END
$fn$
"""  # noqa: S608 - fixed SQL fragments only, no external input

_AUDIT_SCOPE_OK = f"""
CREATE FUNCTION public.nexus_gateway_audit_scope_ok(
    p_tenant uuid, p_resource_type text, p_resource_id text
) RETURNS boolean
{_INVOKER} STABLE AS $fn$
BEGIN
    -- Tenant must equal the context: a tenant id for tenant events, no tenant context at all for
    -- platform events. The context helper parses app.tenant_id; it does not authenticate it.
    IF p_tenant IS DISTINCT FROM public.nexus_ctx_tenant() THEN
        RETURN false;
    END IF;
    IF p_resource_type = 'budget_counter' THEN
        RETURN EXISTS (
            SELECT 1 FROM public.budget_counters AS c
             WHERE c.counter_key = p_resource_id
               AND (   (p_tenant IS NULL AND c.scope_kind = 'platform' AND c.tenant_id IS NULL)
                    OR (p_tenant IS NOT NULL AND c.scope_kind IN ('tenant', 'api_key')
                        AND c.tenant_id = p_tenant)));
    ELSIF p_resource_type = 'llm_attempt' THEN
        IF p_tenant IS NULL
           OR p_resource_id IS NULL
           OR p_resource_id !~ '^[0-9a-f]{{8}}-([0-9a-f]{{4}}-){{3}}[0-9a-f]{{12}}$' THEN
            RETURN false;
        END IF;
        RETURN EXISTS (SELECT 1 FROM public.llm_attempts AS a
                        WHERE a.attempt_id = p_resource_id::uuid AND a.tenant_id = p_tenant);
    ELSIF p_resource_type = 'tenant' THEN
        RETURN p_tenant IS NOT NULL AND p_resource_id = p_tenant::text;
    END IF;
    RETURN false;
END
$fn$
"""  # noqa: S608 - fixed SQL fragments only, no external input

_FUNCTIONS = [
    _ADMIT, _DUE_ENQUEUE, _SETTLE, _SETTLE_AFTER, _BUDGET_MUTATION_LOCK, _BUDGET_VALIDATE,
    _BUDGET_COUNTER_SYNC, _CONFIG_ACTIVATION_LOCK, _PLATFORM_LIMITS_SYNC, _IMMUTABLE_ROW,
    _FREEZE, _UNFREEZE, _AUDIT_SCOPE_OK,
]  # fmt: skip

# Exact SECURITY DEFINER allowlist (owner nexus_ledger) and the invoker functions (nexus_owner).
DEFINER_FUNCTIONS = (
    "nexus_llm_admit()", "nexus_llm_due_enqueue()", "nexus_llm_settle()",
    "nexus_llm_settle_after()", "nexus_budget_counter_sync()", "nexus_platform_limits_sync()",
    "nexus_freeze_counter(text)", "nexus_unfreeze_counter(text, uuid)",
)  # fmt: skip
INVOKER_FUNCTIONS = (
    "nexus_budget_mutation_lock()", "nexus_budget_validate()", "nexus_config_activation_lock()",
    "nexus_immutable_row()", "nexus_gateway_audit_scope_ok(uuid, text, text)",
)  # fmt: skip

# ------------------------------------------------------------------------------------- triggers


def _immutable(table: str) -> list[str]:
    return [
        f"CREATE TRIGGER trg_{table}_immutable BEFORE UPDATE OR DELETE ON public.{table} "
        "FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
        f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON public.{table} "
        "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_immutable_row()",
    ]


def _no_truncate(table: str) -> str:
    return (
        f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON public.{table} "
        "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_immutable_row()"
    )


_TRIGGERS = [
    *_immutable("catalog_versions"),
    *_immutable("catalog_deployments"),
    *_immutable("platform_budget_versions"),
    *_immutable("llm_attempts"),
    *_immutable("llm_attempt_outcomes"),
    _no_truncate("budgets"),
    _no_truncate("budget_counters"),
    _no_truncate("llm_attempt_due"),
    "CREATE TRIGGER trg_catalog_active_lock BEFORE INSERT OR UPDATE ON public.catalog_active "
    "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_config_activation_lock()",
    "CREATE TRIGGER trg_platform_budget_active_lock BEFORE INSERT OR UPDATE "
    "ON public.platform_budget_active "
    "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_config_activation_lock()",
    "CREATE TRIGGER trg_platform_budget_active_sync AFTER INSERT OR UPDATE "
    "ON public.platform_budget_active "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_platform_limits_sync()",
    "CREATE TRIGGER trg_budgets_lock BEFORE INSERT OR UPDATE ON public.budgets "
    "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_budget_mutation_lock()",
    "CREATE TRIGGER trg_budgets_validate BEFORE INSERT OR UPDATE ON public.budgets "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_budget_validate()",
    "CREATE TRIGGER trg_budgets_counter_sync AFTER INSERT OR UPDATE ON public.budgets "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_budget_counter_sync()",
    # The only BEFORE INSERT trigger on llm_attempts (G2-6).
    "CREATE TRIGGER trg_llm_attempts_admit BEFORE INSERT ON public.llm_attempts "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_llm_admit()",
    "CREATE TRIGGER trg_llm_attempts_due AFTER INSERT ON public.llm_attempts "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_llm_due_enqueue()",
    "CREATE TRIGGER trg_llm_attempt_outcomes_settle BEFORE INSERT ON public.llm_attempt_outcomes "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_llm_settle()",
    "CREATE TRIGGER trg_llm_attempt_outcomes_settled AFTER INSERT "
    "ON public.llm_attempt_outcomes FOR EACH ROW EXECUTE FUNCTION public.nexus_llm_settle_after()",
]

# -------------------------------------------------------------------------------- table grants

_TABLE_GRANTS = [
    # Cancel the bootstrap default privileges (nexus_app would otherwise get full DML).
    *[
        f"REVOKE ALL ON public.{t} FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger"
        for t in _M2_TABLES
    ],
    *[
        f"GRANT SELECT ON public.{t} TO nexus_app, nexus_ledger"
        for t in (
            "catalog_versions",
            "catalog_deployments",
            "catalog_active",
            "platform_budget_versions",
            "platform_budget_active",
        )
    ],
    "GRANT SELECT ON public.budgets TO nexus_app, nexus_ledger",
    "GRANT INSERT (id, tenant_id, scope_kind, api_key_id, period, limit_units, enabled, "
    "created_by, updated_by) ON public.budgets TO nexus_app",
    "GRANT UPDATE (limit_units, enabled, updated_by) ON public.budgets TO nexus_app",
    "GRANT SELECT ON public.budget_counters TO nexus_app, nexus_recon, nexus_ledger",
    "GRANT INSERT (counter_key, scope_kind, tenant_id, api_key_id, budget_id, period, window_id, "
    "lock_rank, limit_units) ON public.budget_counters TO nexus_ledger",
    "GRANT UPDATE (limit_units, total_units, frozen, frozen_at, updated_at) "
    "ON public.budget_counters TO nexus_ledger",
    "GRANT INSERT (attempt_id, tenant_id, request_id, attempt_no, actor_type, user_id, "
    "api_key_id, deployment_id, max_tokens_requested, stream) ON public.llm_attempts TO nexus_app",
    "GRANT SELECT ON public.llm_attempts TO nexus_app, nexus_ledger",
    "GRANT SELECT (attempt_id, tenant_id, reserved_units, counter_keys, windows, expires_at, "
    "created_at) ON public.llm_attempts TO nexus_recon",
    # Only so SELECT ... FOR UPDATE is permitted; every real UPDATE fails (policy + trigger).
    "GRANT UPDATE (expires_at) ON public.llm_attempts TO nexus_ledger",
    "GRANT INSERT (attempt_id, tenant_id, kind, status, error_class, usage_source, input_tokens, "
    "cached_input_tokens, output_tokens, provider_request_id) "
    "ON public.llm_attempt_outcomes TO nexus_app",
    "GRANT SELECT ON public.llm_attempt_outcomes TO nexus_app, nexus_ledger",
    "GRANT INSERT (attempt_id, tenant_id, kind, status, usage_source) "
    "ON public.llm_attempt_outcomes TO nexus_recon",
    "GRANT SELECT (attempt_id, tenant_id, cost_units) ON public.llm_attempt_outcomes "
    "TO nexus_recon",
    "GRANT SELECT ON public.llm_attempt_due TO nexus_recon, nexus_ledger",
    "GRANT UPDATE (claimed_until, claim_count, stuck_at) ON public.llm_attempt_due TO nexus_recon",
    "GRANT INSERT (attempt_id, tenant_id, due_at) ON public.llm_attempt_due TO nexus_ledger",
    "GRANT UPDATE (resolved_at) ON public.llm_attempt_due TO nexus_ledger",
]

# --------------------------------------------------------------- audit_log / tenants (additive)
# M1 policies and grants are untouched. Permissive policies are OR-ed and M1's audit_log_insert
# has no TO clause, so it also applies to the new roles; a narrow *permissive* policy could not
# restrict them. Instead: one permissive WITH CHECK (true) for the two roles, and every real
# constraint in RESTRICTIVE policies (AND-ed). For these roles the effective check is exactly the
# restrictive policy; nexus_app is unaffected (the new policies name other roles).

_AUDIT = [
    "GRANT INSERT (id, tenant_id, actor_type, action, resource_type, resource_id, outcome, "
    "details) ON public.audit_log TO nexus_recon",
    "GRANT INSERT (id, tenant_id, actor_type, actor_id, action, resource_type, resource_id, "
    "outcome, details) ON public.audit_log TO nexus_ledger",
    "GRANT SELECT (tenant_id, action, resource_type, resource_id, created_at, details) "
    "ON public.audit_log TO nexus_recon",
    "CREATE POLICY audit_log_insert_gateway_roles ON public.audit_log AS PERMISSIVE FOR INSERT "
    "TO nexus_recon, nexus_ledger WITH CHECK (true)",
    """
    CREATE POLICY audit_log_insert_recon_scope ON public.audit_log AS RESTRICTIVE FOR INSERT
    TO nexus_recon
    WITH CHECK (
        actor_type = 'task'
        AND (   (action IN ('gateway.budget_denied', 'gateway.budget_denied_counts_lost')
                     AND tenant_id IS NOT NULL AND resource_type = 'tenant')
             OR (action = 'gateway.reconciliation_stuck'
                     AND tenant_id IS NOT NULL AND resource_type = 'llm_attempt')
             OR (action = 'gateway.budget_invariant_unverified'
                     AND resource_type = 'budget_counter'))
        AND public.nexus_gateway_audit_scope_ok(tenant_id, resource_type, resource_id)
    )
    """,
    """
    CREATE POLICY audit_log_insert_ledger_scope ON public.audit_log AS RESTRICTIVE FOR INSERT
    TO nexus_ledger
    WITH CHECK (
        (   (actor_type = 'system' AND actor_id IS NULL
                 AND action = 'gateway.budget_overrun'
                 AND tenant_id IS NOT NULL AND resource_type = 'llm_attempt')
         OR (actor_type = 'system' AND actor_id IS NULL
                 AND action IN ('gateway.budget_invariant_violation',
                                'gateway.budget_invariant_unconfirmed')
                 AND resource_type = 'budget_counter')
         OR (actor_type = 'operator' AND actor_id IS NOT NULL
                 AND action = 'gateway.budget_unfrozen'
                 AND resource_type = 'budget_counter'))
        AND public.nexus_gateway_audit_scope_ok(tenant_id, resource_type, resource_id)
    )
    """,
    "CREATE POLICY audit_log_select_recon_scope ON public.audit_log AS RESTRICTIVE FOR SELECT "
    "TO nexus_recon USING (action = 'gateway.budget_denied' AND tenant_id IS NOT NULL "
    f"AND tenant_id = {_CTX})",
    # Per-tenant reconciler tasks check the tenant's status (M1 tenants_select policy applies).
    "GRANT SELECT (id, status) ON public.tenants TO nexus_recon",
]

_AUDIT_DOWN = [
    "DROP POLICY IF EXISTS audit_log_select_recon_scope ON public.audit_log",
    "DROP POLICY IF EXISTS audit_log_insert_ledger_scope ON public.audit_log",
    "DROP POLICY IF EXISTS audit_log_insert_recon_scope ON public.audit_log",
    "DROP POLICY IF EXISTS audit_log_insert_gateway_roles ON public.audit_log",
    "REVOKE ALL ON public.audit_log FROM nexus_recon, nexus_ledger",
    "REVOKE ALL ON public.tenants FROM nexus_recon",
]


def upgrade() -> None:
    op.execute(_PREFLIGHT)
    for ddl in _TABLES:
        op.execute(ddl)
    for table in _M2_TABLES:
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
    for ddl in _POLICIES:
        op.execute(ddl)
    for ddl in _FUNCTIONS:
        op.execute(ddl)
    for ddl in _TRIGGERS:  # created while nexus_owner still owns (and may execute) the functions
        op.execute(ddl)
    # Re-own the definer functions. ALTER ... OWNER needs SET ROLE on the new owner (bootstrap:
    # WITH SET TRUE) and CREATE on the schema for the new owner, granted only for these statements.
    op.execute("GRANT CREATE ON SCHEMA public TO nexus_ledger")
    for signature in DEFINER_FUNCTIONS:
        op.execute(f"ALTER FUNCTION public.{signature} OWNER TO nexus_ledger")
    op.execute("REVOKE CREATE ON SCHEMA public FROM nexus_ledger")
    for ddl in _TABLE_GRANTS:
        op.execute(ddl)
    # Exact EXECUTE grants. Invoker functions: nobody calls them directly; the audit scope helper
    # is evaluated inside the two roles' audit policies.
    for signature in INVOKER_FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC, nexus_app")
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.nexus_gateway_audit_scope_ok(uuid, text, text) "
        "TO nexus_recon, nexus_ledger"
    )
    # Definer functions: only their owner may change their ACL.
    op.execute("SET ROLE nexus_ledger")
    for signature in DEFINER_FUNCTIONS:
        op.execute(
            f"REVOKE ALL ON FUNCTION public.{signature} "
            "FROM PUBLIC, nexus_app, nexus_recon, nexus_owner"
        )
    op.execute("GRANT EXECUTE ON FUNCTION public.nexus_freeze_counter(text) TO nexus_recon")
    op.execute("GRANT EXECUTE ON FUNCTION public.nexus_unfreeze_counter(text, uuid) TO nexus_owner")
    op.execute("RESET ROLE")
    for ddl in _AUDIT:
        op.execute(ddl)


def downgrade() -> None:
    for ddl in _AUDIT_DOWN:
        op.execute(ddl)
    for table in reversed(_M2_TABLES):
        op.execute(f"DROP TABLE IF EXISTS public.{table}")
    for signature in INVOKER_FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS public.{signature}")
    op.execute("SET ROLE nexus_ledger")  # only the owner may drop (membership is SET, not INHERIT)
    for signature in DEFINER_FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS public.{signature}")
    op.execute("RESET ROLE")
