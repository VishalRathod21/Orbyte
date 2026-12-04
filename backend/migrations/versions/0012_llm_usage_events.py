"""LLM usage events: one durable, tenant-isolated row per provider attempt (task G1, ADR-0024).

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-25

Migrations 0001-0011 are untouched. Migration 0011's catalog, budgets and ledger stay isolated and
unchanged in meaning (decision D3): this table is a separate, money-free record of what the
non-streaming gateway (``POST /v1/llm/chat``) asked a provider to do.

**What a row holds.** Who asked (tenant, principal), which operator-defined alias, provider and
provider model were used, whether the provider is external, how the attempt ended, the token
counts the provider reported and the latency. **Never** prompt text, response text or a provider
credential: there is no column that could hold them.

**Isolation.** Row-level security is enabled and forced. The runtime role may only insert rows for
the tenant and principal of its own transaction context and only read rows of that tenant. Rows
are append-only (the 0011 ``nexus_immutable_row`` trigger function rejects UPDATE, DELETE and
TRUNCATE). No other role has any privilege on the table.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CTX = "public.nexus_ctx_tenant()"

_TABLE = """
CREATE TABLE public.llm_usage_events (
    id                   uuid PRIMARY KEY,
    tenant_id            uuid NOT NULL REFERENCES public.tenants (id),
    request_id           text NOT NULL CHECK (request_id ~ '^[A-Za-z0-9._-]{1,128}$'),
    attempt_no           smallint NOT NULL CHECK (attempt_no BETWEEN 1 AND 2),
    actor_type           text NOT NULL CHECK (actor_type IN ('user', 'api_key')),
    user_id              uuid NULL REFERENCES public.users (id),
    api_key_id           uuid NULL,
    model_alias          text NOT NULL CHECK (model_alias ~ '^[a-z][a-z0-9-]{0,63}$'),
    provider             text NOT NULL CHECK (provider ~ '^[a-z][a-z0-9_]{0,31}$'),
    provider_model       text NOT NULL CHECK (char_length(provider_model) BETWEEN 1 AND 200),
    external             boolean NOT NULL,
    status               text NOT NULL CHECK (status IN ('succeeded', 'failed', 'not_sent')),
    error_class          text NULL CHECK (error_class ~ '^[a-z][a-z0-9_]{0,63}$'),
    http_status          smallint NULL CHECK (http_status BETWEEN 100 AND 599),
    usage_source         text NOT NULL CHECK (usage_source IN ('provider_reported', 'unavailable')),
    input_tokens         integer NULL CHECK (input_tokens BETWEEN 0 AND 100000000),
    output_tokens        integer NULL CHECK (output_tokens BETWEEN 0 AND 100000000),
    finish_reason        text NULL CHECK (finish_reason ~ '^[a-z][a-z0-9_]{0,31}$'),
    max_output_tokens    integer NOT NULL CHECK (max_output_tokens BETWEEN 1 AND 10000000),
    latency_ms           integer NOT NULL CHECK (latency_ms BETWEEN 0 AND 600000),
    provider_request_id  text NULL CHECK (provider_request_id ~ '^[A-Za-z0-9._:-]{1,128}$'),
    created_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT ck_llm_usage_events_principal CHECK (
        (actor_type = 'user' AND user_id IS NOT NULL AND api_key_id IS NULL)
        OR (actor_type = 'api_key' AND api_key_id IS NOT NULL AND user_id IS NULL)
    ),
    -- A success carries no error; anything else names its class.
    CONSTRAINT ck_llm_usage_events_outcome CHECK ((status = 'succeeded') = (error_class IS NULL)),
    -- Token counts: both reported by the provider, or both unknown. Never estimated.
    CONSTRAINT ck_llm_usage_events_usage CHECK (
        (usage_source = 'provider_reported' AND input_tokens IS NOT NULL
            AND output_tokens IS NOT NULL)
        OR (usage_source = 'unavailable' AND input_tokens IS NULL AND output_tokens IS NULL)
    ),
    -- A request that was never sent has no provider answer.
    CONSTRAINT ck_llm_usage_events_not_sent CHECK (
        status <> 'not_sent' OR (http_status IS NULL AND usage_source = 'unavailable')
    ),
    CONSTRAINT fk_llm_usage_events_api_key FOREIGN KEY (tenant_id, api_key_id)
        REFERENCES public.api_keys (tenant_id, id)
)
"""

_INDEX = (
    "CREATE INDEX ix_llm_usage_events_tenant_created "
    "ON public.llm_usage_events (tenant_id, created_at)"
)

_POLICIES = [
    # The runtime role writes only for the tenant and principal of its own context.
    f"""
    CREATE POLICY llm_usage_events_app_insert ON public.llm_usage_events FOR INSERT TO nexus_app
    WITH CHECK (
        tenant_id = {_CTX}
        AND (   (actor_type = 'user' AND user_id = public.nexus_ctx_user())
             OR (actor_type = 'api_key' AND public.nexus_ctx_user() IS NULL))
    )
    """,
    f"CREATE POLICY llm_usage_events_app_select ON public.llm_usage_events FOR SELECT "
    f"TO nexus_app USING (tenant_id = {_CTX})",
]

_TRIGGERS = [
    "CREATE TRIGGER trg_llm_usage_events_immutable BEFORE UPDATE OR DELETE "
    "ON public.llm_usage_events FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
    "CREATE TRIGGER trg_llm_usage_events_no_truncate BEFORE TRUNCATE "
    "ON public.llm_usage_events FOR EACH STATEMENT "
    "EXECUTE FUNCTION public.nexus_immutable_row()",
]

_GRANTS = [
    # Cancel the bootstrap default privileges (nexus_app would otherwise get full DML).
    "REVOKE ALL ON public.llm_usage_events FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "GRANT SELECT ON public.llm_usage_events TO nexus_app",
    # created_at is not insertable: the database clock stamps every row.
    "GRANT INSERT (id, tenant_id, request_id, attempt_no, actor_type, user_id, api_key_id, "
    "model_alias, provider, provider_model, external, status, error_class, http_status, "
    "usage_source, input_tokens, output_tokens, finish_reason, max_output_tokens, latency_ms, "
    "provider_request_id) ON public.llm_usage_events TO nexus_app",
]


def upgrade() -> None:
    op.execute(_TABLE)
    op.execute(_INDEX)
    op.execute("ALTER TABLE public.llm_usage_events ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.llm_usage_events FORCE ROW LEVEL SECURITY")
    for ddl in _POLICIES:
        op.execute(ddl)
    for ddl in _TRIGGERS:
        op.execute(ddl)
    for ddl in _GRANTS:
        op.execute(ddl)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS public.llm_usage_events")
