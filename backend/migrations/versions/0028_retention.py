"""Retention and secure purge (Milestone 4.1).

Revision ID: 0028
Revises: 0027
Create Date: 2026-11-30

Migrations 0001-0027 are untouched. This adds the minimum structures for the approved retention
policy (docs/reports/milestone-4-1):

* ``tenant_retention_settings``: a workspace's overrides of the platform defaults. The CHECK
  constraints are the platform limits; only an active **owner** of the workspace may write a row
  (RLS joins memberships and roles), and NULL means "the platform default".
* ``legal_holds``: tenant-, document- or user-scoped holds. Written only with migration
  credentials (the operator CLI); invisible to the runtime role (holds can be confidential);
  append-only except one release. Creating a hold takes the tenant's retention lock exclusively.
* ``retention_document_purges``: the purge schedule, one row per deleted document, inserted by a
  trigger in the same transaction as the soft delete. A row can only be completed once both
  external steps (Qdrant vectors, object-storage bytes) are recorded (CHECK constraint).
* ``retention_purge_log``: what was purged, when, why and by which process. Ids, classes and counts
  only, never content. Append-only for every role.
* ``retention_ledger_outbox`` (closure): every deletion event (document and conversation
  deletions, purges, API-key and membership revocations) is queued here **in the same transaction
  as the deletion** by a trigger. The retention worker drains it within a minute into the separate
  deletion-ledger bucket (and deletes the row only after the object is verified), so a restored
  backup can be made to forget again what was deleted after it.
* ``retention_purge_intents`` (final follow-up, ledger durability): the write-ahead purge intents.
  Every destructive purge function refuses (``NXR05``) unless it is given an intent whose ledger
  record was written to the independent ledger and read back (``durable_at``). Documents: one
  intent per attempt, in the purge transaction; age-based classes: one per class and sweep, with
  the cut-off times, before the first batch; user erasure: one per erasure.
* ``documents.purged_at`` and ``eval_results.answer_redacted_at``.

**Roles.** ``nexus_retention`` (NOLOGIN) owns the SECURITY DEFINER purge functions below.
``nexus_purge`` (the retention worker's login role) has no table privileges at all, only EXECUTE on
those functions. Every function acts only in the transaction's tenant context (or the platform
context: the nil tenant id, which no workspace has), recomputes eligibility from the database
clock (no function accepts a caller-supplied "now"), and checks legal holds after taking the
tenant's retention lock in shared mode, so a hold lands either before a purge (which then refuses)
or after it.

**Triggers.** The append-only guards keep refusing every change for every role, except: DELETE of
retained rows, the document tombstone, the evaluation-answer redaction and the failed-sign-in
e-mail pseudonymisation, each only when ``current_user = 'nexus_retention'`` (only possible inside
the definer functions, which only ``nexus_purge`` may execute). ``nexus_app`` gains nothing.

**Downgrade** refuses while purge records or active legal holds exist (set
``nexus.retention_downgrade = 'allow'`` to override). It restores the original trigger functions,
so the append-only guarantees return exactly as before, and it never restores purged data:
tombstoned documents stay deleted and redacted answers stay empty.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CTX = "public.nexus_ctx_tenant()"

# Platform defaults (approved) and limits. nexus.modules.retention.policy mirrors these; a unit test
# compares the two so they cannot drift.
DEFAULTS = {
    "deleted_document_grace_days": 7,
    "conversation_days": 90,
    "agent_run_days": 90,
    "eval_answer_days": 30,
    "audit_days": 365,
}
# Closure decision A.2: a conversation its user deleted is purged 7 days later (platform value).
DELETED_CONVERSATION_GRACE_DAYS = 7
BOUNDS = {
    "deleted_document_grace_days": (1, 30),
    "conversation_days": (7, 730),
    "agent_run_days": (7, 730),
    "eval_answer_days": (1, 365),
    "audit_days": (365, 2555),
}

_PREFLIGHT = """
DO $pre$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'nexus_retention')
       OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'nexus_purge') THEN
        RAISE EXCEPTION 'retention roles missing: re-run deploy/postgres/bootstrap.sql before 0028';
    END IF;
    IF NOT pg_catalog.pg_has_role(current_user, 'nexus_retention', 'SET') THEN
        RAISE EXCEPTION 'nexus_owner cannot SET ROLE nexus_retention: re-run bootstrap.sql';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles
               WHERE rolname IN ('nexus_retention', 'nexus_purge')
                 AND (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolinherit))
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                  WHERE rolname = 'nexus_retention' AND rolcanlogin)
    THEN
        RAISE EXCEPTION 'retention roles have unsafe attributes: re-run bootstrap.sql';
    END IF;
    IF NOT pg_catalog.has_schema_privilege('nexus_retention', 'public', 'USAGE')
       OR NOT pg_catalog.has_schema_privilege('nexus_purge', 'public', 'USAGE')
       OR NOT pg_catalog.has_database_privilege('nexus_purge', current_database(), 'CONNECT')
    THEN
        RAISE EXCEPTION 'retention role grants missing in this database: re-run bootstrap.sql';
    END IF;
END
$pre$
"""

# ------------------------------------------------------------------------------------- tables


def _bound(column: str) -> str:
    low, high = BOUNDS[column]
    return f"{column} integer NULL CHECK ({column} BETWEEN {low} AND {high})"


_SETTINGS = f"""
CREATE TABLE public.tenant_retention_settings (
    tenant_id   uuid PRIMARY KEY REFERENCES public.tenants (id),
    {_bound("deleted_document_grace_days")},
    {_bound("conversation_days")},
    {_bound("agent_run_days")},
    {_bound("eval_answer_days")},
    {_bound("audit_days")},
    updated_by  uuid NOT NULL REFERENCES public.users (id),
    updated_at  timestamptz NOT NULL DEFAULT clock_timestamp()
)
"""

_OPERATOR_RE = "'^[A-Za-z0-9._@-]{1,64}$'"
_REASON_CHECK = "char_length({c}) BETWEEN 3 AND 500 AND {c} !~ '[[:cntrl:]]' AND {c} = btrim({c})"

_HOLDS = f"""
CREATE TABLE public.legal_holds (
    id              uuid PRIMARY KEY,
    tenant_id       uuid NOT NULL REFERENCES public.tenants (id),
    scope           text NOT NULL CHECK (scope IN ('tenant', 'document', 'user')),
    document_id     uuid NULL,
    user_id         uuid NULL REFERENCES public.users (id),
    reason          text NOT NULL CHECK ({_REASON_CHECK.format(c="reason")}),
    created_by      text NOT NULL CHECK (created_by ~ {_OPERATOR_RE}),
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    released_at     timestamptz NULL,
    released_by     text NULL CHECK (released_by ~ {_OPERATOR_RE}),
    release_reason  text NULL CHECK ({_REASON_CHECK.format(c="release_reason")}),
    CONSTRAINT fk_legal_holds_document FOREIGN KEY (tenant_id, document_id)
        REFERENCES public.documents (tenant_id, id),
    CONSTRAINT ck_legal_holds_target CHECK (
        (scope = 'tenant' AND document_id IS NULL AND user_id IS NULL)
        OR (scope = 'document' AND document_id IS NOT NULL AND user_id IS NULL)
        OR (scope = 'user' AND user_id IS NOT NULL AND document_id IS NULL)
    ),
    CONSTRAINT ck_legal_holds_release CHECK (
        (released_at IS NULL) = (released_by IS NULL)
        AND (released_at IS NULL) = (release_reason IS NULL)
    )
)
"""

_SCHEDULE = """
CREATE TABLE public.retention_document_purges (
    document_id        uuid PRIMARY KEY,
    tenant_id          uuid NOT NULL,
    deleted_at         timestamptz NOT NULL,
    scheduled_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    eligible_at        timestamptz NOT NULL,
    grace_days         integer NOT NULL CHECK (grace_days BETWEEN 1 AND 30),
    attempts           integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 1000000),
    next_attempt_at    timestamptz NULL,
    last_error         text NULL CHECK (last_error ~ '^[a-z][a-z0-9_]{0,63}$'),
    vectors_purged_at  timestamptz NULL,
    object_purged_at   timestamptz NULL,
    completed_at       timestamptz NULL,
    CONSTRAINT fk_retention_document_purges_document FOREIGN KEY (tenant_id, document_id)
        REFERENCES public.documents (tenant_id, id),
    -- The platform minimum grace (1 day) holds for every schedule, however it was created.
    CONSTRAINT ck_retention_document_purges_grace
        CHECK (eligible_at >= deleted_at + interval '1 day'),
    -- A purge is complete only when every storage system is: never a partial "success".
    CONSTRAINT ck_retention_document_purges_complete CHECK (
        completed_at IS NULL
        OR (vectors_purged_at IS NOT NULL AND object_purged_at IS NOT NULL)
    )
)
"""

_LOG = """
CREATE TABLE public.retention_purge_log (
    id           uuid PRIMARY KEY,
    tenant_id    uuid NULL REFERENCES public.tenants (id),
    data_class   text NOT NULL CHECK (data_class IN (
        'document', 'conversation', 'agent_run', 'eval_answers', 'audit',
        'failed_login_email', 'user')),
    record_id    uuid NULL,
    reason       text NOT NULL CHECK (reason IN (
        'document_deleted', 'conversation_deleted', 'retention_expired', 'user_erasure',
        'ledger_replay')),
    policy_days  integer NULL CHECK (policy_days BETWEEN 0 AND 3650),
    process      text NOT NULL CHECK (process ~ '^[A-Za-z0-9._@:/-]{1,128}$'),
    purged_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    details      jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(details) = 'object' AND octet_length(details::text) <= 2048)
)
"""

_OUTBOX = """
CREATE TABLE public.retention_ledger_outbox (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id   uuid NULL REFERENCES public.tenants (id),
    kind        text NOT NULL CHECK (kind IN ('document.deleted', 'conversation.deleted',
                                              'purged', 'api_key.revoked', 'membership.revoked')),
    record_id   uuid NOT NULL,
    at          timestamptz NOT NULL,
    data        jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(data) = 'object' AND octet_length(data::text) <= 2048),
    created_at  timestamptz NOT NULL DEFAULT clock_timestamp()
)
"""

# Final follow-up (ledger durability): the write-ahead purge intents. A destructive purge step is
# accepted by the database only under an intent whose ledger record was written to the independent
# ledger bucket and read back (``durable_at``). Rows are operational (pruned after 35 days); the
# ledger keeps the record.
_INTENTS = """
CREATE TABLE public.retention_purge_intents (
    id          uuid PRIMARY KEY,
    tenant_id   uuid NULL REFERENCES public.tenants (id),
    data_class  text NOT NULL CHECK (data_class IN (
        'document', 'conversation', 'agent_run', 'eval_answers', 'audit', 'user')),
    record_id   uuid NULL,
    payload     jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(payload) = 'object' AND octet_length(payload::text) <= 2048),
    source      text NOT NULL DEFAULT 'purge' CHECK (source IN ('purge', 'ledger_replay')),
    created_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    durable_at  timestamptz NULL,
    CONSTRAINT ck_retention_purge_intents_record
        CHECK ((record_id IS NOT NULL) = (data_class IN ('document', 'user')))
)
"""

_COLUMNS = [
    "ALTER TABLE public.documents ADD COLUMN purged_at timestamptz NULL",
    "ALTER TABLE public.documents ADD CONSTRAINT ck_documents_purged "
    "CHECK (purged_at IS NULL OR deleted_at IS NOT NULL)",
    "ALTER TABLE public.eval_results ADD COLUMN answer_redacted_at timestamptz NULL",
    "ALTER TABLE public.eval_results ADD CONSTRAINT ck_eval_results_redacted "
    "CHECK (answer_redacted_at IS NULL OR answer IS NULL)",
]

_INDEXES = [
    "CREATE INDEX ix_legal_holds_active ON public.legal_holds (tenant_id) "
    "WHERE released_at IS NULL",
    "CREATE INDEX ix_retention_document_purges_due ON public.retention_document_purges "
    "(tenant_id, eligible_at) WHERE completed_at IS NULL",
    "CREATE INDEX ix_retention_purge_log_tenant ON public.retention_purge_log "
    "(tenant_id, purged_at)",
    "CREATE INDEX ix_retention_purge_log_purged_at ON public.retention_purge_log (purged_at)",
    "CREATE INDEX ix_retention_purge_intents_record ON public.retention_purge_intents "
    "(tenant_id, data_class, record_id) WHERE durable_at IS NOT NULL",
    "CREATE INDEX ix_retention_purge_intents_created ON public.retention_purge_intents "
    "(tenant_id, created_at)",
    # Retention scans (time-ordered, per tenant).
    "CREATE INDEX ix_conversations_retention ON public.conversations (tenant_id, updated_at)",
    "CREATE INDEX ix_agent_runs_retention ON public.agent_runs (tenant_id, finished_at) "
    "WHERE finished_at IS NOT NULL",
    "CREATE INDEX ix_eval_results_retention ON public.eval_results (tenant_id, created_at) "
    "WHERE answer IS NOT NULL",
    "CREATE INDEX ix_audit_log_failed_login_email ON public.audit_log (created_at) "
    "WHERE tenant_id IS NULL AND action = 'auth.login.failed' AND details ? 'email'",
]

_NEW_TABLES = (
    "tenant_retention_settings", "legal_holds", "retention_document_purges",
    "retention_purge_log", "retention_ledger_outbox", "retention_purge_intents",
)  # fmt: skip

# ------------------------------------------------------------------------------- helpers

_INVOKER = "LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp"
_DEFINER = "LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
_NIL = "'00000000-0000-0000-0000-000000000000'::uuid"

_HELPERS = [
    # The tenant's retention lock: purges take it shared, hold creation exclusive.
    """
    CREATE FUNCTION public.nexus_retention_lock_key(p_tenant uuid) RETURNS bigint
    LANGUAGE sql IMMUTABLE PARALLEL SAFE SET search_path = pg_catalog, public AS $fn$
        SELECT pg_catalog.hashtextextended('nexus.retention:' || p_tenant::text, 0)
    $fn$
    """,
    # The workspace of the transaction; never the platform context, never missing.
    f"""
    CREATE FUNCTION public.nexus_retention_tenant() RETURNS uuid
    {_INVOKER} AS $fn$
    DECLARE
        t uuid := public.nexus_ctx_tenant();
    BEGIN
        IF t IS NULL OR t = {_NIL} THEN
            RAISE EXCEPTION 'retention requires a workspace context'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN t;
    END
    $fn$
    """,
    # The platform context: the nil tenant id (no workspace has it) and no user.
    f"""
    CREATE FUNCTION public.nexus_retention_platform() RETURNS boolean
    LANGUAGE sql STABLE SET search_path = pg_catalog, public AS $fn$
        SELECT public.nexus_ctx_tenant() IS NOT DISTINCT FROM {_NIL}
           AND public.nexus_ctx_user() IS NULL
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    f"""
    CREATE FUNCTION public.nexus_retention_require_platform() RETURNS void
    {_INVOKER} AS $fn$
    BEGIN
        IF NOT public.nexus_retention_platform() THEN
            RAISE EXCEPTION 'retention requires the platform context'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END
    $fn$
    """,
    # Effective retention days for one class (the workspace's setting or the platform default).
    f"""
    CREATE FUNCTION public.nexus_retention_days(p_tenant uuid, p_class text) RETURNS integer
    LANGUAGE sql STABLE SET search_path = pg_catalog, public AS $fn$
        SELECT CASE p_class
            WHEN 'deleted_document_grace_days'
                THEN coalesce(s.deleted_document_grace_days,
                              {DEFAULTS["deleted_document_grace_days"]})
            WHEN 'conversation_days'
                THEN coalesce(s.conversation_days, {DEFAULTS["conversation_days"]})
            WHEN 'agent_run_days' THEN coalesce(s.agent_run_days, {DEFAULTS["agent_run_days"]})
            WHEN 'eval_answer_days'
                THEN coalesce(s.eval_answer_days, {DEFAULTS["eval_answer_days"]})
            WHEN 'audit_days' THEN coalesce(s.audit_days, {DEFAULTS["audit_days"]})
        END
        FROM (SELECT 1) AS one
        LEFT JOIN public.tenant_retention_settings AS s ON s.tenant_id = p_tenant
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Is anything of this tenant held? Called after taking the lock, in its own statement, so it
    # reads every hold committed before the lock was granted (READ COMMITTED snapshot per query).
    """
    CREATE FUNCTION public.nexus_retention_held(p_tenant uuid, p_document uuid, p_user uuid)
    RETURNS boolean
    LANGUAGE sql VOLATILE SET search_path = pg_catalog, public AS $fn$
        SELECT EXISTS (
            SELECT 1 FROM public.legal_holds AS h
            WHERE h.tenant_id = p_tenant AND h.released_at IS NULL
              AND (h.scope = 'tenant'
                   OR (h.scope = 'document' AND h.document_id = p_document)
                   OR (h.scope = 'user' AND h.user_id = p_user))
        )
    $fn$
    """,
    f"""
    CREATE FUNCTION public.nexus_retention_lock(p_tenant uuid) RETURNS void
    {_INVOKER} AS $fn$
    BEGIN
        PERFORM pg_catalog.pg_advisory_xact_lock_shared(public.nexus_retention_lock_key(p_tenant));
    END
    $fn$
    """,
    # Is the acting user an active owner of the workspace? (retention settings writes)
    """
    CREATE FUNCTION public.nexus_retention_is_owner() RETURNS boolean
    LANGUAGE sql STABLE SET search_path = pg_catalog, public AS $fn$
        SELECT EXISTS (
            SELECT 1 FROM public.memberships AS m
            JOIN public.roles AS r ON r.id = m.role_id
            WHERE m.tenant_id = public.nexus_ctx_tenant()
              AND m.user_id = public.nexus_ctx_user()
              AND m.status = 'active'
              AND r.name = 'owner' AND r.tenant_id IS NULL
        )
    $fn$
    """,
    # Final follow-up: the payload of a durable intent for exactly this scope, class and record,
    # or NXR05. Every destructive purge function calls it before deleting anything.
    """
    CREATE FUNCTION public.nexus_retention_intent_payload(
        p_intent uuid, p_tenant uuid, p_class text, p_record uuid)
    RETURNS jsonb
    LANGUAGE plpgsql STABLE SET search_path = pg_catalog, public, pg_temp AS $fn$
    DECLARE
        v jsonb;
    BEGIN
        SELECT i.payload || pg_catalog.jsonb_build_object('source', i.source) INTO v
          FROM public.retention_purge_intents AS i
         WHERE i.id = p_intent AND i.tenant_id IS NOT DISTINCT FROM p_tenant
           AND i.data_class = p_class AND i.record_id IS NOT DISTINCT FROM p_record
           AND i.durable_at IS NOT NULL;
        IF v IS NULL THEN
            RAISE EXCEPTION 'no durable ledger intent for this purge' USING ERRCODE = 'NXR05';
        END IF;
        RETURN v;
    END
    $fn$
    """,
    """
    CREATE FUNCTION public.nexus_retention_require_document_intent(p_tenant uuid, p_document uuid)
    RETURNS void
    LANGUAGE plpgsql STABLE SET search_path = pg_catalog, public, pg_temp AS $fn$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.retention_purge_intents AS i
                        WHERE i.tenant_id = p_tenant AND i.data_class = 'document'
                          AND i.record_id = p_document AND i.durable_at IS NOT NULL) THEN
            RAISE EXCEPTION 'no durable ledger intent for this document purge'
                USING ERRCODE = 'NXR05';
        END IF;
    END
    $fn$
    """,
]

HELPER_FUNCTIONS = (
    "nexus_retention_lock_key(uuid)", "nexus_retention_tenant()", "nexus_retention_platform()",
    "nexus_retention_require_platform()", "nexus_retention_days(uuid, text)",
    "nexus_retention_held(uuid, uuid, uuid)", "nexus_retention_lock(uuid)",
    "nexus_retention_is_owner()", "nexus_retention_intent_payload(uuid, uuid, text, uuid)",
    "nexus_retention_require_document_intent(uuid, uuid)",
)  # fmt: skip

# ----------------------------------------------------------------------------- trigger guards

_GUARDS = [
    # DELETE of retained rows: only the retention definer role (inside the purge functions).
    f"""
    CREATE FUNCTION public.nexus_retention_delete_guard() RETURNS trigger
    {_INVOKER} AS $fn$
    BEGIN
        IF TG_OP <> 'DELETE' OR TG_WHEN <> 'BEFORE' OR TG_LEVEL <> 'ROW' THEN
            RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF current_user <> 'nexus_retention' THEN
            RAISE EXCEPTION '% is append-only (% rejected)', TG_TABLE_NAME, TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN OLD;
    END
    $fn$
    """,
    # Evaluation results stay immutable except one redaction: the answer text, by retention.
    f"""
    CREATE FUNCTION public.nexus_retention_eval_result_guard() RETURNS trigger
    {_INVOKER} AS $fn$
    BEGIN
        IF TG_OP <> 'UPDATE' OR TG_WHEN <> 'BEFORE' OR TG_LEVEL <> 'ROW' THEN
            RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF current_user = 'nexus_retention'
           AND OLD.answer IS NOT NULL AND NEW.answer IS NULL
           AND OLD.answer_redacted_at IS NULL AND NEW.answer_redacted_at IS NOT NULL
           AND (NEW.id, NEW.tenant_id, NEW.run_id, NEW.case_id, NEW.answer_status,
                NEW.retrieved_documents, NEW.retrieval_hit, NEW.passed, NEW.failures,
                NEW.latency_ms, NEW.created_at)
               IS NOT DISTINCT FROM
               (OLD.id, OLD.tenant_id, OLD.run_id, OLD.case_id, OLD.answer_status,
                OLD.retrieved_documents, OLD.retrieval_hit, OLD.passed, OLD.failures,
                OLD.latency_ms, OLD.created_at) THEN
            NEW.answer_redacted_at := pg_catalog.clock_timestamp();
            RETURN NEW;
        END IF;
        RAISE EXCEPTION '% is append-only (% rejected)', TG_TABLE_NAME, TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END
    $fn$
    """,
    # Audit rows: append-only, except deletion after the retention period and replacing a failed
    # sign-in's plaintext e-mail with its keyed hash, both only by retention.
    f"""
    CREATE FUNCTION public.nexus_retention_audit_guard() RETURNS trigger
    {_INVOKER} AS $fn$
    BEGIN
        IF TG_WHEN <> 'BEFORE' OR TG_LEVEL <> 'ROW' OR TG_OP NOT IN ('UPDATE', 'DELETE') THEN
            RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF current_user = 'nexus_retention' THEN
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            -- Closure A.6: only the keyed fingerprint stays (no address, no domain).
            IF OLD.action = 'auth.login.failed' AND OLD.tenant_id IS NULL
               AND (OLD.details ? 'email' OR OLD.details ? 'email_domain')
               AND NOT NEW.details ? 'email' AND NOT NEW.details ? 'email_domain'
               AND NEW.details ->> 'email_hash' ~ '^[0-9a-f]{{64}}$'
               AND (NEW.details - 'email_hash')
                   = (OLD.details - 'email' - 'email_domain' - 'email_hash')
               AND (NEW.id, NEW.tenant_id, NEW.created_at, NEW.actor_type, NEW.actor_id,
                    NEW.session_id, NEW.action, NEW.resource_type, NEW.resource_id,
                    NEW.outcome, NEW.request_id, NEW.ip, NEW.user_agent)
                   IS NOT DISTINCT FROM
                   (OLD.id, OLD.tenant_id, OLD.created_at, OLD.actor_type, OLD.actor_id,
                    OLD.session_id, OLD.action, OLD.resource_type, OLD.resource_id,
                    OLD.outcome, OLD.request_id, OLD.ip, OLD.user_agent) THEN
                RETURN NEW;
            END IF;
        END IF;
        RAISE EXCEPTION 'audit_log is append-only (% rejected)', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END
    $fn$
    """,
    # Legal holds: created by an operator under the tenant's exclusive retention lock (it waits for
    # running purges and blocks new ones until it commits), then released at most once.
    f"""
    CREATE FUNCTION public.nexus_legal_hold_guard() RETURNS trigger
    {_INVOKER} AS $fn$
    BEGIN
        IF TG_WHEN <> 'BEFORE' OR TG_LEVEL <> 'ROW' OR TG_OP NOT IN ('INSERT', 'UPDATE') THEN
            RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF TG_OP = 'INSERT' THEN
            IF NEW.released_at IS NOT NULL THEN
                RAISE EXCEPTION 'a legal hold starts active' USING ERRCODE = 'check_violation';
            END IF;
            PERFORM pg_catalog.pg_advisory_xact_lock(
                public.nexus_retention_lock_key(NEW.tenant_id));
            NEW.created_at := pg_catalog.clock_timestamp();
            RETURN NEW;
        END IF;
        IF OLD.released_at IS NOT NULL THEN
            RAISE EXCEPTION 'a released legal hold cannot change'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF NEW.released_at IS NULL
           OR (NEW.id, NEW.tenant_id, NEW.scope, NEW.document_id, NEW.user_id, NEW.reason,
               NEW.created_by, NEW.created_at)
              IS DISTINCT FROM
              (OLD.id, OLD.tenant_id, OLD.scope, OLD.document_id, OLD.user_id, OLD.reason,
               OLD.created_by, OLD.created_at) THEN
            RAISE EXCEPTION 'the only change to a legal hold is releasing it'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.released_at := pg_catalog.clock_timestamp();
        RETURN NEW;
    END
    $fn$
    """,
    # Workspace settings: the server stamps the change time.
    f"""
    CREATE FUNCTION public.nexus_retention_settings_stamp() RETURNS trigger
    {_INVOKER} AS $fn$
    BEGIN
        IF TG_OP = 'UPDATE' AND NEW.tenant_id IS DISTINCT FROM OLD.tenant_id THEN
            RAISE EXCEPTION 'settings belong to one workspace'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.updated_at := pg_catalog.clock_timestamp();
        RETURN NEW;
    END
    $fn$
    """,
    # The schedule only moves forward: identity fixed, steps recorded once, completion final.
    f"""
    CREATE FUNCTION public.nexus_retention_schedule_guard() RETURNS trigger
    {_INVOKER} AS $fn$
    BEGIN
        IF (NEW.document_id, NEW.tenant_id, NEW.deleted_at, NEW.scheduled_at)
           IS DISTINCT FROM (OLD.document_id, OLD.tenant_id, OLD.deleted_at, OLD.scheduled_at)
        THEN
            RAISE EXCEPTION 'purge schedule identity is immutable'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF OLD.completed_at IS NOT NULL THEN
            RAISE EXCEPTION 'a completed purge is final' USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF (OLD.vectors_purged_at IS NOT NULL
            AND NEW.vectors_purged_at IS DISTINCT FROM OLD.vectors_purged_at)
           OR (OLD.object_purged_at IS NOT NULL
               AND NEW.object_purged_at IS DISTINCT FROM OLD.object_purged_at)
           OR NEW.attempts < OLD.attempts THEN
            RAISE EXCEPTION 'purge progress never goes back'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END
    $fn$
    """,
    # A purged document's chunks never come back (an ingestion racing a purge is refused).
    f"""
    CREATE FUNCTION public.nexus_retention_chunk_insert_guard() RETURNS trigger
    {_INVOKER} AS $fn$
    BEGIN
        IF EXISTS (SELECT 1 FROM public.documents AS d
                   WHERE d.tenant_id = NEW.tenant_id AND d.id = NEW.document_id
                     AND d.purged_at IS NOT NULL) THEN
            RAISE EXCEPTION 'the document was purged' USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
]

GUARD_FUNCTIONS = (
    "nexus_retention_delete_guard()", "nexus_retention_eval_result_guard()",
    "nexus_retention_audit_guard()", "nexus_legal_hold_guard()",
    "nexus_retention_settings_stamp()", "nexus_retention_schedule_guard()",
    "nexus_retention_chunk_insert_guard()",
)  # fmt: skip

# The document soft-delete guard (0013), extended by the two retention transitions. The rest of the
# body is 0013's, unchanged; downgrade restores 0013's exactly (_SOFT_DELETE_0013).
_SOFT_DELETE_0028 = """
CREATE OR REPLACE FUNCTION public.nexus_document_soft_delete() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    IF TG_RELID <> 'public.documents'::regclass OR TG_OP <> 'UPDATE'
       OR TG_WHEN <> 'BEFORE' OR TG_LEVEL <> 'ROW' THEN
        RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF current_user = 'nexus_retention' THEN
        -- 0028: the purge tombstone. A deleted document keeps its id, tenant, timestamps and
        -- deleter; its name and content hash are redacted and purged_at is stamped. Once.
        IF OLD.deleted_at IS NOT NULL AND OLD.purged_at IS NULL AND NEW.purged_at IS NOT NULL
           AND (NEW.id, NEW.tenant_id, NEW.content_type, NEW.size_bytes, NEW.storage_key,
                NEW.created_by_type, NEW.created_by_user_id, NEW.created_by_api_key_id,
                NEW.created_at, NEW.deleted_at, NEW.deleted_by_type, NEW.deleted_by_user_id,
                NEW.deleted_by_api_key_id)
               IS NOT DISTINCT FROM
               (OLD.id, OLD.tenant_id, OLD.content_type, OLD.size_bytes, OLD.storage_key,
                OLD.created_by_type, OLD.created_by_user_id, OLD.created_by_api_key_id,
                OLD.created_at, OLD.deleted_at, OLD.deleted_by_type, OLD.deleted_by_user_id,
                OLD.deleted_by_api_key_id)
           AND NEW.filename = 'purged' AND NEW.content_sha256 = pg_catalog.repeat('0', 64) THEN
            NEW.purged_at := pg_catalog.clock_timestamp();
            RETURN NEW;
        END IF;
        -- 0028: re-applying a deletion from the ledger after a restore keeps its original time.
        IF OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL AND NEW.purged_at IS NULL
           AND NEW.deleted_at <= pg_catalog.clock_timestamp()
           AND NEW.deleted_at >= OLD.created_at
           AND (NEW.id, NEW.tenant_id, NEW.filename, NEW.content_type, NEW.size_bytes,
                NEW.content_sha256, NEW.storage_key, NEW.created_by_type, NEW.created_by_user_id,
                NEW.created_by_api_key_id, NEW.created_at)
               IS NOT DISTINCT FROM
               (OLD.id, OLD.tenant_id, OLD.filename, OLD.content_type, OLD.size_bytes,
                OLD.content_sha256, OLD.storage_key, OLD.created_by_type, OLD.created_by_user_id,
                OLD.created_by_api_key_id, OLD.created_at) THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'retention may only tombstone a deleted document or re-apply a deletion'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.deleted_at IS NOT NULL THEN
        RAISE EXCEPTION 'document is deleted and can no longer change'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.deleted_at IS NULL THEN
        RAISE EXCEPTION 'the only permitted change to a document is deleting it'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- Everything except the deletion fields is immutable, for every role.
    IF (NEW.id, NEW.tenant_id, NEW.filename, NEW.content_type, NEW.size_bytes,
        NEW.content_sha256, NEW.storage_key, NEW.created_by_type, NEW.created_by_user_id,
        NEW.created_by_api_key_id, NEW.created_at, NEW.purged_at)
       IS DISTINCT FROM
       (OLD.id, OLD.tenant_id, OLD.filename, OLD.content_type, OLD.size_bytes,
        OLD.content_sha256, OLD.storage_key, OLD.created_by_type, OLD.created_by_user_id,
        OLD.created_by_api_key_id, OLD.created_at, OLD.purged_at) THEN
        RAISE EXCEPTION 'document metadata is immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- The database clock stamps the deletion, whatever the statement supplied.
    NEW.deleted_at := pg_catalog.clock_timestamp();
    RETURN NEW;
END
$fn$
"""

# Verbatim from 0013 (restored on downgrade).
_SOFT_DELETE_0013 = """
CREATE OR REPLACE FUNCTION public.nexus_document_soft_delete() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    IF TG_RELID <> 'public.documents'::regclass OR TG_OP <> 'UPDATE'
       OR TG_WHEN <> 'BEFORE' OR TG_LEVEL <> 'ROW' THEN
        RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.deleted_at IS NOT NULL THEN
        RAISE EXCEPTION 'document is deleted and can no longer change'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.deleted_at IS NULL THEN
        RAISE EXCEPTION 'the only permitted change to a document is deleting it'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- Everything except the deletion fields is immutable, for every role.
    IF (NEW.id, NEW.tenant_id, NEW.filename, NEW.content_type, NEW.size_bytes,
        NEW.content_sha256, NEW.storage_key, NEW.created_by_type, NEW.created_by_user_id,
        NEW.created_by_api_key_id, NEW.created_at)
       IS DISTINCT FROM
       (OLD.id, OLD.tenant_id, OLD.filename, OLD.content_type, OLD.size_bytes,
        OLD.content_sha256, OLD.storage_key, OLD.created_by_type, OLD.created_by_user_id,
        OLD.created_by_api_key_id, OLD.created_at) THEN
        RAISE EXCEPTION 'document metadata is immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- The database clock stamps the deletion, whatever the statement supplied.
    NEW.deleted_at := pg_catalog.clock_timestamp();
    RETURN NEW;
END
$fn$
"""

# Tables whose `trg_<t>_immutable BEFORE UPDATE OR DELETE` (nexus_immutable_row) is split into an
# unchanged UPDATE guard and the retention DELETE guard.
_SPLIT_IMMUTABLE = (
    "document_chunks", "document_screening_history", "document_judge_verdicts",
    "conversation_messages", "agent_run_events",
)  # fmt: skip
# Tables whose `trg_<t>_no_delete BEFORE DELETE` (nexus_immutable_row) becomes the retention guard.
_SPLIT_NO_DELETE = ("document_trust", "document_ingestion_progress")


def _trigger_changes() -> list[str]:
    ddl: list[str] = []
    for t in _SPLIT_IMMUTABLE:
        ddl += [
            f"DROP TRIGGER trg_{t}_immutable ON public.{t}",
            f"CREATE TRIGGER trg_{t}_immutable BEFORE UPDATE ON public.{t} "
            "FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
            f"CREATE TRIGGER trg_{t}_retention_delete BEFORE DELETE ON public.{t} "
            "FOR EACH ROW EXECUTE FUNCTION public.nexus_retention_delete_guard()",
        ]
    for t in _SPLIT_NO_DELETE:
        ddl += [
            f"DROP TRIGGER trg_{t}_no_delete ON public.{t}",
            f"CREATE TRIGGER trg_{t}_retention_delete BEFORE DELETE ON public.{t} "
            "FOR EACH ROW EXECUTE FUNCTION public.nexus_retention_delete_guard()",
        ]
    ddl += [
        "DROP TRIGGER trg_eval_results_immutable ON public.eval_results",
        "CREATE TRIGGER trg_eval_results_immutable BEFORE DELETE ON public.eval_results "
        "FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
        "CREATE TRIGGER trg_eval_results_redaction BEFORE UPDATE ON public.eval_results "
        "FOR EACH ROW EXECUTE FUNCTION public.nexus_retention_eval_result_guard()",
        "DROP TRIGGER trg_audit_log_no_update_delete ON public.audit_log",
        "CREATE TRIGGER trg_audit_log_no_update_delete BEFORE UPDATE OR DELETE "
        "ON public.audit_log FOR EACH ROW EXECUTE FUNCTION public.nexus_retention_audit_guard()",
        "CREATE TRIGGER trg_document_chunks_not_purged BEFORE INSERT ON public.document_chunks "
        "FOR EACH ROW EXECUTE FUNCTION public.nexus_retention_chunk_insert_guard()",
        # New tables.
        "CREATE TRIGGER trg_legal_holds_guard BEFORE INSERT OR UPDATE ON public.legal_holds "
        "FOR EACH ROW EXECUTE FUNCTION public.nexus_legal_hold_guard()",
        "CREATE TRIGGER trg_legal_holds_no_delete BEFORE DELETE ON public.legal_holds "
        "FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
        "CREATE TRIGGER trg_tenant_retention_settings_stamp BEFORE INSERT OR UPDATE "
        "ON public.tenant_retention_settings FOR EACH ROW "
        "EXECUTE FUNCTION public.nexus_retention_settings_stamp()",
        "CREATE TRIGGER trg_retention_document_purges_guard BEFORE UPDATE "
        "ON public.retention_document_purges FOR EACH ROW "
        "EXECUTE FUNCTION public.nexus_retention_schedule_guard()",
        "CREATE TRIGGER trg_retention_purge_log_immutable BEFORE UPDATE OR DELETE "
        "ON public.retention_purge_log FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
    ]
    ddl += [
        f"CREATE TRIGGER trg_{t}_no_truncate BEFORE TRUNCATE ON public.{t} "
        "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_immutable_row()"
        for t in _NEW_TABLES
    ]
    return ddl


def _trigger_restore() -> list[str]:
    ddl: list[str] = []
    for t in _SPLIT_IMMUTABLE:
        ddl += [
            f"DROP TRIGGER IF EXISTS trg_{t}_retention_delete ON public.{t}",
            f"DROP TRIGGER IF EXISTS trg_{t}_immutable ON public.{t}",
            f"CREATE TRIGGER trg_{t}_immutable BEFORE UPDATE OR DELETE ON public.{t} "
            "FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
        ]
    for t in _SPLIT_NO_DELETE:
        ddl += [
            f"DROP TRIGGER IF EXISTS trg_{t}_retention_delete ON public.{t}",
            f"CREATE TRIGGER trg_{t}_no_delete BEFORE DELETE ON public.{t} "
            "FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
        ]
    ddl += [
        "DROP TRIGGER IF EXISTS trg_eval_results_redaction ON public.eval_results",
        "DROP TRIGGER IF EXISTS trg_eval_results_immutable ON public.eval_results",
        "CREATE TRIGGER trg_eval_results_immutable BEFORE UPDATE OR DELETE ON public.eval_results "
        "FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
        "DROP TRIGGER IF EXISTS trg_audit_log_no_update_delete ON public.audit_log",
        "CREATE TRIGGER trg_audit_log_no_update_delete BEFORE UPDATE OR DELETE "
        "ON public.audit_log FOR EACH ROW EXECUTE FUNCTION public.nexus_audit_log_append_only()",
        "DROP TRIGGER IF EXISTS trg_document_chunks_not_purged ON public.document_chunks",
        "DROP TRIGGER IF EXISTS trg_documents_retention_schedule ON public.documents",
        "DROP TRIGGER IF EXISTS trg_conversations_retention_ledger ON public.conversations",
        "DROP TRIGGER IF EXISTS trg_api_keys_retention_ledger ON public.api_keys",
        "DROP TRIGGER IF EXISTS trg_memberships_retention_ledger ON public.memberships",
    ]
    return ddl


# ---------------------------------------------------------------------- definer functions
# Owned by nexus_retention; EXECUTE only for nexus_purge (and the trigger function for nobody).

_AUDIT_INSERT = """
    INSERT INTO public.audit_log (id, tenant_id, actor_type, action, resource_type, resource_id,
                                  outcome, details)
    VALUES (gen_random_uuid(), {tenant}, 'system', {action}, {rtype}, {rid}, 'success', {details})
"""


def _audit(tenant: str, action: str, rtype: str, rid: str, details: str) -> str:
    return _AUDIT_INSERT.format(
        tenant=tenant, action=f"'{action}'", rtype=rtype, rid=rid, details=details
    )


def _log(tenant: str, data_class: str, record: str, reason: str, days: str, details: str) -> str:  # noqa: PLR0917 - SQL fragments
    return f"""
    INSERT INTO public.retention_purge_log (id, tenant_id, data_class, record_id, reason,
                                            policy_days, process, details)
    VALUES (gen_random_uuid(), {tenant}, '{data_class}', {record}, {reason}, {days}, p_process,
            {details})
    """  # noqa: S608 - fixed SQL fragments only, no external input


_DEFINERS = [
    # Trigger: schedule the purge in the soft-delete transaction (any code path, any role).
    f"""
    CREATE FUNCTION public.nexus_retention_schedule_document() RETURNS trigger
    {_DEFINER} AS $fn$
    DECLARE
        grace integer := public.nexus_retention_days(NEW.tenant_id, 'deleted_document_grace_days');
    BEGIN
        INSERT INTO public.retention_document_purges
            (document_id, tenant_id, deleted_at, eligible_at, grace_days)
        VALUES (NEW.id, NEW.tenant_id, NEW.deleted_at,
                NEW.deleted_at + pg_catalog.make_interval(days => grace), grace)
        ON CONFLICT (document_id) DO NOTHING;
        INSERT INTO public.retention_ledger_outbox (tenant_id, kind, record_id, at, data)
        SELECT NEW.tenant_id, 'document.deleted', NEW.id, NEW.deleted_at,
               pg_catalog.jsonb_build_object(
                   'deleted_by_type', NEW.deleted_by_type,
                   'deleted_by_user_id', NEW.deleted_by_user_id,
                   'deleted_by_api_key_id', NEW.deleted_by_api_key_id,
                   'eligible_at', s.eligible_at)
          FROM public.retention_document_purges AS s WHERE s.document_id = NEW.id;
        RETURN NULL;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Every workspace id (the sweep's iteration). Ids only.
    f"""
    CREATE FUNCTION public.nexus_retention_tenants() RETURNS SETOF uuid
    {_DEFINER} AS $fn$
    BEGIN
        RETURN QUERY SELECT t.id FROM public.tenants AS t ORDER BY t.id;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # The workspace's effective policy and whether it is under a tenant-wide hold.
    f"""
    CREATE FUNCTION public.nexus_retention_policy() RETURNS jsonb
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
    BEGIN
        RETURN pg_catalog.jsonb_build_object(
            'deleted_document_grace_days',
                public.nexus_retention_days(t, 'deleted_document_grace_days'),
            'conversation_days', public.nexus_retention_days(t, 'conversation_days'),
            'agent_run_days', public.nexus_retention_days(t, 'agent_run_days'),
            'eval_answer_days', public.nexus_retention_days(t, 'eval_answer_days'),
            'audit_days', public.nexus_retention_days(t, 'audit_days'),
            'tenant_held', public.nexus_retention_held(t, NULL, NULL));
    END
    $fn$
    """,
    # Reconciliation: deleted documents without a schedule (deleted before 0028, or any anomaly)
    # get one, with a full grace period from now.
    f"""
    CREATE FUNCTION public.nexus_retention_schedule_missing(p_limit integer) RETURNS integer
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        grace integer := public.nexus_retention_days(t, 'deleted_document_grace_days');
        n integer;
    BEGIN
        INSERT INTO public.retention_document_purges
            (document_id, tenant_id, deleted_at, eligible_at, grace_days)
        SELECT d.id, d.tenant_id, d.deleted_at,
               greatest(d.deleted_at, pg_catalog.clock_timestamp())
                   + pg_catalog.make_interval(days => grace),
               grace
          FROM public.documents AS d
         WHERE d.tenant_id = t AND d.deleted_at IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM public.retention_document_purges AS s
                           WHERE s.document_id = d.id)
         ORDER BY d.deleted_at
         LIMIT least(greatest(p_limit, 1), 10000)
        ON CONFLICT (document_id) DO NOTHING;
        GET DIAGNOSTICS n = ROW_COUNT;
        RETURN n;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Due, unheld documents (the sweep publishes one purge task each).
    f"""
    CREATE FUNCTION public.nexus_retention_due_documents(p_limit integer)
    RETURNS TABLE (document_id uuid)
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
    BEGIN
        RETURN QUERY
        SELECT s.document_id FROM public.retention_document_purges AS s
          JOIN public.documents AS d ON d.tenant_id = s.tenant_id AND d.id = s.document_id
         WHERE s.tenant_id = t AND s.completed_at IS NULL
           AND s.eligible_at <= pg_catalog.clock_timestamp()
           AND (s.next_attempt_at IS NULL OR s.next_attempt_at <= pg_catalog.clock_timestamp())
           AND NOT public.nexus_retention_held(t, s.document_id, d.created_by_user_id)
         ORDER BY s.eligible_at
         LIMIT least(greatest(p_limit, 1), 1000);
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Claim one document's purge for this transaction: the row lock is the lease (a duplicate
    # delivery gets "busy"; a killed worker's transaction rolls back and frees it), and the shared
    # tenant lock keeps holds out until this transaction ends.
    f"""
    CREATE FUNCTION public.nexus_retention_claim_document(p_document uuid) RETURNS jsonb
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        s public.retention_document_purges;
        d public.documents;
    BEGIN
        PERFORM public.nexus_retention_lock(t);
        SELECT * INTO s FROM public.retention_document_purges AS r
         WHERE r.tenant_id = t AND r.document_id = p_document
         FOR UPDATE SKIP LOCKED;
        IF NOT FOUND THEN
            IF EXISTS (SELECT 1 FROM public.retention_document_purges AS r
                       WHERE r.tenant_id = t AND r.document_id = p_document) THEN
                RETURN '{{"status": "busy"}}'::jsonb;
            END IF;
            RETURN '{{"status": "not_scheduled"}}'::jsonb;
        END IF;
        IF s.completed_at IS NOT NULL THEN
            RETURN '{{"status": "completed"}}'::jsonb;
        END IF;
        IF s.eligible_at > pg_catalog.clock_timestamp() THEN
            RETURN pg_catalog.jsonb_build_object('status', 'not_due',
                                                 'eligible_at', s.eligible_at);
        END IF;
        SELECT * INTO d FROM public.documents AS x WHERE x.tenant_id = t AND x.id = p_document;
        IF NOT FOUND OR d.deleted_at IS NULL THEN  -- unreachable: soft deletion is final
            RETURN '{{"status": "not_deleted"}}'::jsonb;
        END IF;
        IF public.nexus_retention_held(t, p_document, d.created_by_user_id) THEN
            RETURN '{{"status": "held"}}'::jsonb;
        END IF;
        RETURN pg_catalog.jsonb_build_object(
            'status', 'claimed', 'storage_key', d.storage_key,
            'vectors_done', s.vectors_purged_at IS NOT NULL,
            'object_done', s.object_purged_at IS NOT NULL,
            'attempts', s.attempts, 'grace_days', s.grace_days);
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Record that one external system no longer holds the document (verified by the caller).
    f"""
    CREATE FUNCTION public.nexus_retention_record_document_step(p_document uuid, p_step text)
    RETURNS void
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        s public.retention_document_purges;
    BEGIN
        IF p_step NOT IN ('vectors', 'object') THEN
            RAISE EXCEPTION 'unknown purge step' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        PERFORM public.nexus_retention_lock(t);
        SELECT * INTO s FROM public.retention_document_purges AS r
         WHERE r.tenant_id = t AND r.document_id = p_document FOR UPDATE;
        IF NOT FOUND OR s.completed_at IS NOT NULL
           OR s.eligible_at > pg_catalog.clock_timestamp() THEN
            RAISE EXCEPTION 'document purge is not in progress' USING ERRCODE = 'NXR01';
        END IF;
        -- Ledger durability: no external deletion is recorded before its intent is in the ledger.
        PERFORM public.nexus_retention_require_document_intent(t, p_document);
        UPDATE public.retention_document_purges SET
            vectors_purged_at = CASE WHEN p_step = 'vectors'
                THEN coalesce(vectors_purged_at, pg_catalog.clock_timestamp())
                ELSE vectors_purged_at END,
            object_purged_at = CASE WHEN p_step = 'object'
                THEN coalesce(object_purged_at, pg_catalog.clock_timestamp())
                ELSE object_purged_at END
         WHERE tenant_id = t AND document_id = p_document;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # A failed attempt: counted, explained, retried later (backoff 2^n minutes, at most 6 h).
    f"""
    CREATE FUNCTION public.nexus_retention_fail_document(p_document uuid, p_error text)
    RETURNS void
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
    BEGIN
        UPDATE public.retention_document_purges SET
            attempts = attempts + 1,
            last_error = p_error,
            next_attempt_at = pg_catalog.clock_timestamp()
                + pg_catalog.make_interval(mins => least(360, (2 ^ least(attempts, 9))::integer))
         WHERE tenant_id = t AND document_id = p_document AND completed_at IS NULL;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Finish: delete the extracted text and every derived row, tombstone the document, record the
    # purge. Refuses unless both external steps are recorded (and the CHECK backs that up).
    f"""
    CREATE FUNCTION public.nexus_retention_finish_document(
        p_document uuid, p_process text, p_details jsonb)
    RETURNS jsonb
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        s public.retention_document_purges;
        d public.documents;
        n_chunks integer; n_verdicts integer; n_history integer; n_trust integer;
        n_progress integer; n_ingestions integer; n_runs integer := 0;
        run_row record;
        counts jsonb;
    BEGIN
        PERFORM public.nexus_retention_lock(t);
        SELECT * INTO s FROM public.retention_document_purges AS r
         WHERE r.tenant_id = t AND r.document_id = p_document FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'document purge is not scheduled' USING ERRCODE = 'NXR01';
        END IF;
        IF s.completed_at IS NOT NULL THEN
            RETURN '{{"status": "completed"}}'::jsonb;
        END IF;
        IF s.eligible_at > pg_catalog.clock_timestamp() THEN
            RAISE EXCEPTION 'document purge is not due' USING ERRCODE = 'NXR01';
        END IF;
        SELECT * INTO d FROM public.documents AS x WHERE x.tenant_id = t AND x.id = p_document;
        IF d.deleted_at IS NULL THEN
            RAISE EXCEPTION 'document is not deleted' USING ERRCODE = 'NXR01';
        END IF;
        IF public.nexus_retention_held(t, p_document, d.created_by_user_id) THEN
            RAISE EXCEPTION 'document is under a legal hold' USING ERRCODE = 'NXR02';
        END IF;
        IF s.vectors_purged_at IS NULL OR s.object_purged_at IS NULL THEN
            RAISE EXCEPTION 'external purge steps are incomplete' USING ERRCODE = 'NXR03';
        END IF;
        PERFORM public.nexus_retention_require_document_intent(t, p_document);
        -- Closure A.3: an unfinished agent run holds copies of retrieved passages in its checkpoint
        -- (and tool results in its approvals). A run that holds this document's text ends now,
        -- failed with `source_purged`, and every copy goes with it (finished runs have none).
        FOR run_row IN
            SELECT x.id FROM public.agent_runs AS x
             WHERE x.tenant_id = t AND x.status IN ('running', 'awaiting_approval')
               AND x.checkpoint IS NOT NULL
               AND pg_catalog.strpos(x.checkpoint::text, p_document::text) > 0
        LOOP
            UPDATE public.approval_requests SET status = 'cancelled', arguments = NULL
             WHERE tenant_id = t AND run_id = run_row.id AND status = 'pending';
            UPDATE public.approval_requests SET outcome_result = NULL
             WHERE tenant_id = t AND run_id = run_row.id AND outcome_result IS NOT NULL;
            UPDATE public.agent_runs
               SET status = 'failed', error_code = 'source_purged', checkpoint = NULL
             WHERE tenant_id = t AND id = run_row.id;
            INSERT INTO public.agent_run_events (id, tenant_id, run_id, type, payload)
            VALUES (gen_random_uuid(), t, run_row.id, 'finished',
                    pg_catalog.jsonb_build_object('status', 'failed',
                                                  'error_code', 'source_purged'));
            n_runs := n_runs + 1;
        END LOOP;
        DELETE FROM public.document_judge_verdicts WHERE tenant_id = t AND document_id = p_document;
        GET DIAGNOSTICS n_verdicts = ROW_COUNT;
        DELETE FROM public.document_trust WHERE tenant_id = t AND document_id = p_document;
        GET DIAGNOSTICS n_trust = ROW_COUNT;
        DELETE FROM public.document_screening_history
         WHERE tenant_id = t AND document_id = p_document;
        GET DIAGNOSTICS n_history = ROW_COUNT;
        DELETE FROM public.document_ingestion_progress
         WHERE tenant_id = t AND document_id = p_document;
        GET DIAGNOSTICS n_progress = ROW_COUNT;
        DELETE FROM public.document_chunks WHERE tenant_id = t AND document_id = p_document;
        GET DIAGNOSTICS n_chunks = ROW_COUNT;
        DELETE FROM public.document_ingestions WHERE tenant_id = t AND document_id = p_document;
        GET DIAGNOSTICS n_ingestions = ROW_COUNT;
        IF d.purged_at IS NULL THEN
            UPDATE public.documents
               SET filename = 'purged', content_sha256 = pg_catalog.repeat('0', 64),
                   purged_at = pg_catalog.clock_timestamp()
             WHERE tenant_id = t AND id = p_document;
        END IF;
        UPDATE public.retention_document_purges
           SET completed_at = pg_catalog.clock_timestamp(), last_error = NULL,
               next_attempt_at = NULL
         WHERE tenant_id = t AND document_id = p_document;
        counts := pg_catalog.jsonb_build_object(
            'chunks', n_chunks, 'judge_verdicts', n_verdicts, 'screening_history', n_history,
            'trust', n_trust, 'progress', n_progress, 'ingestions', n_ingestions,
            'runs_ended', n_runs)
            || coalesce(p_details, '{{}}'::jsonb);
        {_log("t", "document", "p_document", "'document_deleted'", "s.grace_days", "counts")};
        {_audit("t", "retention.document_purged", "'document'", "p_document::text", "counts")};
        RETURN counts || '{{"status": "purged"}}'::jsonb;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Conversations without activity for the workspace's period (90 days by default).
    f"""
    CREATE FUNCTION public.nexus_retention_purge_conversations(
        p_intent uuid, p_limit integer, p_process text)
    RETURNS integer
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        days integer := public.nexus_retention_days(t, 'conversation_days');
        intent_v jsonb := public.nexus_retention_intent_payload(p_intent, t, 'conversation', NULL);
        replay boolean := (intent_v ->> 'source') = 'ledger_replay';
        -- Never later than the current policy allows; a replayed intent (its own recorded
        -- cut-off, e.g. a period shortened after the backup) never later than the platform minimum.
        cutoff timestamptz := least((intent_v ->> 'cutoff')::timestamptz,
            pg_catalog.clock_timestamp() - pg_catalog.make_interval(
                days => CASE WHEN replay THEN {BOUNDS["conversation_days"][0]} ELSE days END));
        dcutoff timestamptz := least((intent_v ->> 'deleted_cutoff')::timestamptz,
            pg_catalog.clock_timestamp()
            - pg_catalog.make_interval(days => {DELETED_CONVERSATION_GRACE_DAYS}));
        c record;
        n_messages integer;
        total integer := 0;
    BEGIN
        PERFORM public.nexus_retention_lock(t);
        IF public.nexus_retention_held(t, NULL, NULL) THEN
            RETURN 0;
        END IF;
        FOR c IN
            SELECT x.id, x.user_id,
                   (x.deleted_at IS NOT NULL AND x.deleted_at < dcutoff) AS deleted_expired
              FROM public.conversations AS x
             WHERE x.tenant_id = t
               AND (x.updated_at < cutoff
                    OR (x.deleted_at IS NOT NULL AND x.deleted_at < dcutoff))
               AND NOT public.nexus_retention_held(t, NULL, x.user_id)
             ORDER BY x.updated_at
             LIMIT least(greatest(p_limit, 1), 1000)
             FOR UPDATE SKIP LOCKED
        LOOP
            DELETE FROM public.conversation_messages
             WHERE tenant_id = t AND conversation_id = c.id;
            GET DIAGNOSTICS n_messages = ROW_COUNT;
            DELETE FROM public.conversations WHERE tenant_id = t AND id = c.id;
            {
        _log(
            "t",
            "conversation",
            "c.id",
            "CASE WHEN c.deleted_expired THEN 'conversation_deleted' ELSE 'retention_expired' END",
            f"CASE WHEN c.deleted_expired THEN {DELETED_CONVERSATION_GRACE_DAYS} ELSE days END",
            "pg_catalog.jsonb_build_object('messages', n_messages)",
        )
    };
            total := total + 1;
        END LOOP;
        IF total > 0 THEN
            {
        _audit(
            "t",
            "retention.conversations_purged",
            "NULL",
            "NULL",
            "pg_catalog.jsonb_build_object('count', total, 'policy_days', days)",
        )
    };
        END IF;
        RETURN total;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Finished agent runs older than the workspace's period, with their events and approvals.
    f"""
    CREATE FUNCTION public.nexus_retention_purge_agent_runs(
        p_intent uuid, p_limit integer, p_process text)
    RETURNS integer
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        days integer := public.nexus_retention_days(t, 'agent_run_days');
        intent_v jsonb := public.nexus_retention_intent_payload(p_intent, t, 'agent_run', NULL);
        replay boolean := (intent_v ->> 'source') = 'ledger_replay';
        -- Never later than the current policy allows; a replayed intent (its own recorded
        -- cut-off, e.g. a period shortened after the backup) never later than the platform minimum.
        cutoff timestamptz := least((intent_v ->> 'cutoff')::timestamptz,
            pg_catalog.clock_timestamp() - pg_catalog.make_interval(
                days => CASE WHEN replay THEN {BOUNDS["agent_run_days"][0]} ELSE days END));
        r record;
        n_events integer; n_approvals integer; n_runs integer;
        total integer := 0;
    BEGIN
        PERFORM public.nexus_retention_lock(t);
        IF public.nexus_retention_held(t, NULL, NULL) THEN
            RETURN 0;
        END IF;
        FOR r IN
            SELECT x.id FROM public.agent_runs AS x
             WHERE x.tenant_id = t AND x.finished_at IS NOT NULL
               AND x.status NOT IN ('queued', 'running', 'awaiting_approval')
               AND x.finished_at < cutoff
               AND NOT public.nexus_retention_held(t, NULL, x.created_by)
             ORDER BY x.finished_at
             LIMIT least(greatest(p_limit, 1), 1000)
             -- No row lock (it would need UPDATE on agent_runs, which retention doesn't hold):
             -- a finished run no longer changes, and a concurrent duplicate deletes nothing.
        LOOP
            DELETE FROM public.agent_run_events WHERE tenant_id = t AND run_id = r.id;
            GET DIAGNOSTICS n_events = ROW_COUNT;
            DELETE FROM public.approval_requests WHERE tenant_id = t AND run_id = r.id;
            GET DIAGNOSTICS n_approvals = ROW_COUNT;
            DELETE FROM public.agent_runs WHERE tenant_id = t AND id = r.id;
            GET DIAGNOSTICS n_runs = ROW_COUNT;
            CONTINUE WHEN n_runs = 0;
            {
        _log(
            "t",
            "agent_run",
            "r.id",
            "'retention_expired'",
            "days",
            "pg_catalog.jsonb_build_object('events', n_events, 'approvals', n_approvals)",
        )
    };
            total := total + 1;
        END LOOP;
        IF total > 0 THEN
            {
        _audit(
            "t",
            "retention.agent_runs_purged",
            "NULL",
            "NULL",
            "pg_catalog.jsonb_build_object('count', total, 'policy_days', days)",
        )
    };
        END IF;
        RETURN total;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Evaluation answers older than the workspace's period: the text is redacted; scores stay.
    f"""
    CREATE FUNCTION public.nexus_retention_redact_eval_answers(
        p_intent uuid, p_limit integer, p_process text)
    RETURNS integer
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        days integer := public.nexus_retention_days(t, 'eval_answer_days');
        intent_v jsonb := public.nexus_retention_intent_payload(p_intent, t, 'eval_answers', NULL);
        replay boolean := (intent_v ->> 'source') = 'ledger_replay';
        -- Never later than the current policy allows; a replayed intent (its own recorded
        -- cut-off, e.g. a period shortened after the backup) never later than the platform minimum.
        cutoff timestamptz := least((intent_v ->> 'cutoff')::timestamptz,
            pg_catalog.clock_timestamp() - pg_catalog.make_interval(
                days => CASE WHEN replay THEN {BOUNDS["eval_answer_days"][0]} ELSE days END));
        g record;
        runs uuid[];
        total integer := 0;
    BEGIN
        PERFORM public.nexus_retention_lock(t);
        IF public.nexus_retention_held(t, NULL, NULL) THEN
            RETURN 0;
        END IF;
        WITH picked AS (
                SELECT x.id, x.run_id FROM public.eval_results AS x
                  JOIN public.eval_runs AS er ON er.tenant_id = x.tenant_id AND er.id = x.run_id
                 WHERE x.tenant_id = t AND x.answer IS NOT NULL
                   AND x.created_at < cutoff
                   AND NOT public.nexus_retention_held(t, NULL, er.created_by)
                 ORDER BY x.created_at
                 LIMIT least(greatest(p_limit, 1), 5000)
                 FOR UPDATE OF x SKIP LOCKED
            ), redacted AS (
                UPDATE public.eval_results AS e
                   SET answer = NULL, answer_redacted_at = pg_catalog.clock_timestamp()
                  FROM picked WHERE e.id = picked.id
                RETURNING e.run_id
            )
        SELECT coalesce(pg_catalog.array_agg(run_id), '{{}}') INTO runs FROM redacted;
        FOR g IN SELECT r AS run_id, count(*)::integer AS n FROM unnest(runs) AS r GROUP BY r
        LOOP
            {
        _log(
            "t",
            "eval_answers",
            "g.run_id",
            "'retention_expired'",
            "days",
            "pg_catalog.jsonb_build_object('answers', g.n)",
        )
    };
            total := total + g.n;
        END LOOP;
        IF total > 0 THEN
            {
        _audit(
            "t",
            "retention.eval_answers_redacted",
            "NULL",
            "NULL",
            "pg_catalog.jsonb_build_object('count', total, 'policy_days', days)",
        )
    };
        END IF;
        RETURN total;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Audit rows older than the period: the workspace's rows in a workspace context, tenant-less
    # rows (platform default) in the platform context.
    f"""
    CREATE FUNCTION public.nexus_retention_purge_audit(
        p_intent uuid, p_limit integer, p_process text)
    RETURNS integer
    {_DEFINER} AS $fn$
    DECLARE
        platform boolean := public.nexus_retention_platform();
        t uuid;
        days integer;
        n integer;
        oldest timestamptz;
        intent_v jsonb;
        cutoff timestamptz;
    BEGIN
        IF platform THEN
            t := NULL;
            days := {DEFAULTS["audit_days"]};
        ELSE
            t := public.nexus_retention_tenant();
            days := public.nexus_retention_days(t, 'audit_days');
            PERFORM public.nexus_retention_lock(t);
            IF public.nexus_retention_held(t, NULL, NULL) THEN
                RETURN 0;
            END IF;
        END IF;
        intent_v := public.nexus_retention_intent_payload(p_intent, t, 'audit', NULL);
        cutoff := least((intent_v ->> 'cutoff')::timestamptz,
            pg_catalog.clock_timestamp() - pg_catalog.make_interval(
                days => CASE WHEN (intent_v ->> 'source') = 'ledger_replay'
                             THEN {BOUNDS["audit_days"][0]} ELSE days END));
        WITH gone AS (
            DELETE FROM public.audit_log AS a
             WHERE a.id IN (
                SELECT x.id FROM public.audit_log AS x
                 WHERE x.tenant_id IS NOT DISTINCT FROM t
                   AND x.created_at < cutoff
                 ORDER BY x.created_at
                 LIMIT least(greatest(p_limit, 1), 10000))
            RETURNING a.created_at
        )
        SELECT count(*)::integer, min(created_at) INTO n, oldest FROM gone;
        IF n > 0 THEN
            {
        _log(
            "t",
            "audit",
            "NULL",
            "'retention_expired'",
            "days",
            "pg_catalog.jsonb_build_object('rows', n, 'oldest', oldest)",
        )
    };
            {
        _audit(
            "t",
            "retention.audit_purged",
            "NULL",
            "NULL",
            "pg_catalog.jsonb_build_object('count', n, 'policy_days', days)",
        )
    };
        END IF;
        RETURN n;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Failed sign-ins still holding a plaintext e-mail (written before 0028): a batch to hash.
    f"""
    CREATE FUNCTION public.nexus_retention_failed_login_batch(p_limit integer)
    RETURNS TABLE (id uuid, email text)
    {_DEFINER} AS $fn$
    BEGIN
        PERFORM public.nexus_retention_require_platform();
        RETURN QUERY
        SELECT a.id, a.details ->> 'email' FROM public.audit_log AS a
         WHERE a.tenant_id IS NULL AND a.action = 'auth.login.failed'
           AND (a.details ? 'email' OR a.details ? 'email_domain')
         ORDER BY a.created_at
         LIMIT least(greatest(p_limit, 1), 5000);
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    f"""
    CREATE FUNCTION public.nexus_retention_pseudonymise_failed_logins(
        p_ids uuid[], p_hashes text[], p_process text)
    RETURNS integer
    {_DEFINER} AS $fn$
    DECLARE
        n integer;
    BEGIN
        PERFORM public.nexus_retention_require_platform();
        IF cardinality(p_ids) IS DISTINCT FROM cardinality(p_hashes)
           OR cardinality(p_ids) > 5000 THEN
            RAISE EXCEPTION 'mismatched pseudonymisation batch'
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- The address and any domain go; only the keyed fingerprint stays (closure A.6).
        UPDATE public.audit_log AS a
           SET details = (a.details - 'email' - 'email_domain')
                         || pg_catalog.jsonb_build_object(
                                'email_hash', coalesce(v.h, a.details ->> 'email_hash'))
          FROM unnest(p_ids, p_hashes) AS v(i, h)
         WHERE a.id = v.i AND a.tenant_id IS NULL AND a.action = 'auth.login.failed'
           AND (a.details ? 'email' OR a.details ? 'email_domain')
           AND (v.h IS NOT NULL OR NOT a.details ? 'email')
           AND coalesce(v.h, a.details ->> 'email_hash') ~ '^[0-9a-f]{{64}}$';
        GET DIAGNOSTICS n = ROW_COUNT;
        IF n > 0 THEN
            {
        _log(
            "NULL",
            "failed_login_email",
            "NULL",
            "'retention_expired'",
            "NULL",
            "pg_catalog.jsonb_build_object('rows', n)",
        )
    };
        END IF;
        RETURN n;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Counts of what is eligible now (dry run / status). Counts only.
    f"""
    CREATE FUNCTION public.nexus_retention_report() RETURNS jsonb
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        now_ timestamptz := pg_catalog.clock_timestamp();
    BEGIN
        RETURN public.nexus_retention_policy() || pg_catalog.jsonb_build_object(
            'documents_scheduled', (SELECT count(*) FROM public.retention_document_purges AS s
                WHERE s.tenant_id = t AND s.completed_at IS NULL),
            'documents_due', (SELECT count(*) FROM public.retention_document_purges AS s
                WHERE s.tenant_id = t AND s.completed_at IS NULL AND s.eligible_at <= now_),
            'documents_failing', (SELECT count(*) FROM public.retention_document_purges AS s
                WHERE s.tenant_id = t AND s.completed_at IS NULL AND s.last_error IS NOT NULL),
            'documents_purged', (SELECT count(*) FROM public.retention_document_purges AS s
                WHERE s.tenant_id = t AND s.completed_at IS NOT NULL),
            'documents_unscheduled', (SELECT count(*) FROM public.documents AS d
                WHERE d.tenant_id = t AND d.deleted_at IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM public.retention_document_purges AS s
                                  WHERE s.document_id = d.id)),
            'conversations_due', (SELECT count(*) FROM public.conversations AS c
                WHERE c.tenant_id = t AND c.updated_at < now_ - pg_catalog.make_interval(
                    days => public.nexus_retention_days(t, 'conversation_days'))),
            'agent_runs_due', (SELECT count(*) FROM public.agent_runs AS r
                WHERE r.tenant_id = t AND r.finished_at IS NOT NULL
                  AND r.status NOT IN ('queued', 'running', 'awaiting_approval')
                  AND r.finished_at < now_ - pg_catalog.make_interval(
                    days => public.nexus_retention_days(t, 'agent_run_days'))),
            'eval_answers_due', (SELECT count(*) FROM public.eval_results AS e
                WHERE e.tenant_id = t AND e.answer IS NOT NULL
                  AND e.created_at < now_ - pg_catalog.make_interval(
                    days => public.nexus_retention_days(t, 'eval_answer_days'))),
            'audit_due', (SELECT count(*) FROM public.audit_log AS a
                WHERE a.tenant_id = t AND a.created_at < now_ - pg_catalog.make_interval(
                    days => public.nexus_retention_days(t, 'audit_days'))));
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Final follow-up (ledger durability): open a purge intent. Eligibility and holds are checked
    # as the purge will check them; nothing is opened when nothing is due. The caller writes the
    # returned record to the ledger bucket, reads it back, then calls intent_durable.
    f"""
    CREATE FUNCTION public.nexus_retention_intent_open(p_class text, p_record uuid)
    RETURNS jsonb
    {_DEFINER} AS $fn$
    DECLARE
        platform boolean := public.nexus_retention_platform();
        t uuid;
        days integer;
        now_ts timestamptz := pg_catalog.clock_timestamp();
        cutoff timestamptz;
        dcutoff timestamptz;
        payload jsonb;
        due boolean;
        s public.retention_document_purges;
        d public.documents;
        new_id uuid := gen_random_uuid();
    BEGIN
        IF p_class IS NULL OR p_class NOT IN (
                'document', 'conversation', 'agent_run', 'eval_answers', 'audit', 'user') THEN
            RAISE EXCEPTION 'unknown purge class' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        IF (p_record IS NULL) = (p_class IN ('document', 'user')) THEN
            RAISE EXCEPTION 'purge intent record mismatch'
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
        IF p_class = 'user' OR (p_class = 'audit' AND platform) THEN
            PERFORM public.nexus_retention_require_platform();
            t := NULL;
        ELSE
            t := public.nexus_retention_tenant();
            PERFORM public.nexus_retention_lock(t);
        END IF;
        IF p_class = 'document' THEN
            SELECT * INTO s FROM public.retention_document_purges AS r
             WHERE r.tenant_id = t AND r.document_id = p_record;
            SELECT * INTO d FROM public.documents AS x WHERE x.tenant_id = t AND x.id = p_record;
            IF s.document_id IS NULL OR s.completed_at IS NOT NULL OR s.eligible_at > now_ts
               OR d.id IS NULL OR d.deleted_at IS NULL
               OR public.nexus_retention_held(t, p_record, d.created_by_user_id) THEN
                RETURN '{{"status": "not_eligible"}}'::jsonb;
            END IF;
            payload := pg_catalog.jsonb_build_object(
                'deleted_at', d.deleted_at, 'deleted_by_type', d.deleted_by_type,
                'deleted_by_user_id', d.deleted_by_user_id,
                'deleted_by_api_key_id', d.deleted_by_api_key_id,
                'eligible_at', s.eligible_at, 'grace_days', s.grace_days);
        ELSIF p_class = 'user' THEN
            IF EXISTS (SELECT 1 FROM public.legal_holds AS h
                        WHERE h.scope = 'user' AND h.user_id = p_record
                          AND h.released_at IS NULL) THEN
                RAISE EXCEPTION 'the user is under a legal hold' USING ERRCODE = 'NXR02';
            END IF;
            payload := '{{}}'::jsonb;
        ELSE
            IF t IS NOT NULL AND public.nexus_retention_held(t, NULL, NULL) THEN
                RETURN '{{"status": "nothing_due"}}'::jsonb;
            END IF;
            IF p_class = 'conversation' THEN
                days := public.nexus_retention_days(t, 'conversation_days');
                cutoff := now_ts - pg_catalog.make_interval(days => days);
                dcutoff := now_ts - pg_catalog.make_interval(
                    days => {DELETED_CONVERSATION_GRACE_DAYS});
                SELECT EXISTS (SELECT 1 FROM public.conversations AS x
                    WHERE x.tenant_id = t
                      AND (x.updated_at < cutoff
                           OR (x.deleted_at IS NOT NULL AND x.deleted_at < dcutoff))
                      AND NOT public.nexus_retention_held(t, NULL, x.user_id)) INTO due;
            ELSIF p_class = 'agent_run' THEN
                days := public.nexus_retention_days(t, 'agent_run_days');
                cutoff := now_ts - pg_catalog.make_interval(days => days);
                SELECT EXISTS (SELECT 1 FROM public.agent_runs AS x
                    WHERE x.tenant_id = t AND x.finished_at IS NOT NULL
                      AND x.status NOT IN ('queued', 'running', 'awaiting_approval')
                      AND x.finished_at < cutoff
                      AND NOT public.nexus_retention_held(t, NULL, x.created_by)) INTO due;
            ELSIF p_class = 'eval_answers' THEN
                days := public.nexus_retention_days(t, 'eval_answer_days');
                cutoff := now_ts - pg_catalog.make_interval(days => days);
                SELECT EXISTS (SELECT 1 FROM public.eval_results AS x
                    JOIN public.eval_runs AS er ON er.tenant_id = x.tenant_id AND er.id = x.run_id
                    WHERE x.tenant_id = t AND x.answer IS NOT NULL AND x.created_at < cutoff
                      AND NOT public.nexus_retention_held(t, NULL, er.created_by)) INTO due;
            ELSE  -- audit
                days := CASE WHEN t IS NULL THEN {DEFAULTS["audit_days"]}
                             ELSE public.nexus_retention_days(t, 'audit_days') END;
                cutoff := now_ts - pg_catalog.make_interval(days => days);
                SELECT EXISTS (SELECT 1 FROM public.audit_log AS x
                    WHERE x.tenant_id IS NOT DISTINCT FROM t AND x.created_at < cutoff) INTO due;
            END IF;
            IF NOT due THEN
                RETURN '{{"status": "nothing_due"}}'::jsonb;
            END IF;
            payload := pg_catalog.jsonb_build_object('policy_days', days, 'cutoff', cutoff);
            IF dcutoff IS NOT NULL THEN
                payload := payload || pg_catalog.jsonb_build_object('deleted_cutoff', dcutoff);
            END IF;
        END IF;
        DELETE FROM public.retention_purge_intents AS i
         WHERE i.tenant_id IS NOT DISTINCT FROM t
           AND i.created_at < now_ts - interval '35 days';
        INSERT INTO public.retention_purge_intents (id, tenant_id, data_class, record_id, payload)
        VALUES (new_id, t, p_class, p_record, payload);
        RETURN pg_catalog.jsonb_build_object(
            'status', 'open', 'intent_id', new_id, 'tenant_id', t, 'data_class', p_class,
            'record_id', p_record, 'created_at', now_ts, 'payload', payload);
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # The intent's ledger record was written and read back: destructive steps may now run.
    f"""
    CREATE FUNCTION public.nexus_retention_intent_durable(p_intent uuid) RETURNS void
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := CASE WHEN public.nexus_retention_platform() THEN NULL
                       ELSE public.nexus_retention_tenant() END;
    BEGIN
        UPDATE public.retention_purge_intents
           SET durable_at = coalesce(durable_at, pg_catalog.clock_timestamp())
         WHERE id = p_intent AND tenant_id IS NOT DISTINCT FROM t;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'unknown purge intent' USING ERRCODE = 'NXR05';
        END IF;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Replay: an intent read back from the ledger after a restore is durable by definition.
    f"""
    CREATE FUNCTION public.nexus_retention_intent_restore(
        p_intent uuid, p_class text, p_record uuid, p_payload jsonb)
    RETURNS text
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := CASE WHEN public.nexus_retention_platform() THEN NULL
                       ELSE public.nexus_retention_tenant() END;
    BEGIN
        IF p_class NOT IN ('conversation', 'agent_run', 'eval_answers', 'audit')
           OR p_record IS NOT NULL OR (t IS NULL AND p_class <> 'audit') THEN
            RAISE EXCEPTION 'only age-based intents are restored' USING ERRCODE = 'NXR05';
        END IF;
        INSERT INTO public.retention_purge_intents
            (id, tenant_id, data_class, record_id, payload, source, durable_at)
        VALUES (p_intent, t, p_class, NULL, coalesce(p_payload, '{{}}'::jsonb), 'ledger_replay',
                pg_catalog.clock_timestamp())
        ON CONFLICT (id) DO UPDATE
            SET source = 'ledger_replay',
                durable_at = coalesce(retention_purge_intents.durable_at, EXCLUDED.durable_at)
            WHERE retention_purge_intents.tenant_id IS NOT DISTINCT FROM EXCLUDED.tenant_id
              AND retention_purge_intents.data_class = EXCLUDED.data_class;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'purge intent id belongs to another scope' USING ERRCODE = 'NXR05';
        END IF;
        RETURN 'restored';
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Ledger (closure B): drain the outbox in the platform context. The row locks are held while
    # the caller writes and verifies each object in the ledger bucket; `done` deletes the rows in
    # the same transaction. Concurrent workers take disjoint rows (SKIP LOCKED); a crash rolls
    # back and the rows are written again (object keys are idempotent).
    f"""
    CREATE FUNCTION public.nexus_retention_outbox_claim(p_limit integer)
    RETURNS TABLE (id bigint, tenant_id uuid, kind text, record_id uuid, at timestamptz,
                   data jsonb)
    {_DEFINER} AS $fn$
    BEGIN
        PERFORM public.nexus_retention_require_platform();
        RETURN QUERY
        SELECT o.id, o.tenant_id, o.kind, o.record_id, o.at, o.data
          FROM public.retention_ledger_outbox AS o
         ORDER BY o.id
         LIMIT least(greatest(p_limit, 1), 1000)
         FOR UPDATE SKIP LOCKED;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    f"""
    CREATE FUNCTION public.nexus_retention_outbox_done(p_ids bigint[]) RETURNS integer
    {_DEFINER} AS $fn$
    DECLARE
        n integer;
    BEGIN
        PERFORM public.nexus_retention_require_platform();
        DELETE FROM public.retention_ledger_outbox WHERE id = ANY(p_ids);
        GET DIAGNOSTICS n = ROW_COUNT;
        RETURN n;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Ledger triggers: queue the event in the deleting transaction (any role, any code path).
    f"""
    CREATE FUNCTION public.nexus_retention_ledger_conversation() RETURNS trigger
    {_DEFINER} AS $fn$
    BEGIN
        INSERT INTO public.retention_ledger_outbox (tenant_id, kind, record_id, at)
        VALUES (NEW.tenant_id, 'conversation.deleted', NEW.id, NEW.deleted_at);
        RETURN NULL;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    f"""
    CREATE FUNCTION public.nexus_retention_ledger_api_key() RETURNS trigger
    {_DEFINER} AS $fn$
    BEGIN
        INSERT INTO public.retention_ledger_outbox (tenant_id, kind, record_id, at)
        VALUES (NEW.tenant_id, 'api_key.revoked', NEW.id, NEW.revoked_at);
        RETURN NULL;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    f"""
    CREATE FUNCTION public.nexus_retention_ledger_membership() RETURNS trigger
    {_DEFINER} AS $fn$
    BEGIN
        INSERT INTO public.retention_ledger_outbox (tenant_id, kind, record_id, at, data)
        VALUES (NEW.tenant_id, 'membership.revoked', NEW.id, pg_catalog.clock_timestamp(),
                pg_catalog.jsonb_build_object('user_id', NEW.user_id));
        RETURN NULL;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    f"""
    CREATE FUNCTION public.nexus_retention_ledger_purge() RETURNS trigger
    {_DEFINER} AS $fn$
    BEGIN
        INSERT INTO public.retention_ledger_outbox (tenant_id, kind, record_id, at, data)
        VALUES (NEW.tenant_id, 'purged', NEW.record_id, NEW.purged_at,
                pg_catalog.jsonb_build_object('data_class', NEW.data_class));
        RETURN NULL;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Replay (closure D): an API key revoked after the backup is revoked again.
    f"""
    CREATE FUNCTION public.nexus_retention_reapply_api_key_revocation(p_key uuid) RETURNS text
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        revoked timestamptz;
    BEGIN
        SELECT k.revoked_at INTO revoked FROM public.api_keys AS k
         WHERE k.tenant_id = t AND k.id = p_key FOR UPDATE;
        IF NOT FOUND THEN
            RETURN 'missing';
        END IF;
        IF revoked IS NOT NULL THEN
            RETURN 'already_revoked';
        END IF;
        UPDATE public.api_keys SET revoked_at = pg_catalog.clock_timestamp()
         WHERE tenant_id = t AND id = p_key;
        RETURN 'reapplied';
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Replay (closure D): every session of the workspace ends after a restore (users sign in
    # again), so a session revoked after the backup can't come back to life.
    f"""
    CREATE FUNCTION public.nexus_retention_revoke_sessions() RETURNS integer
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        n integer;
    BEGIN
        UPDATE public.auth_sessions
           SET revoked_at = pg_catalog.clock_timestamp(), revoked_reason = 'restored_from_backup'
         WHERE tenant_id = t AND revoked_at IS NULL;
        GET DIAGNOSTICS n = ROW_COUNT;
        IF n > 0 THEN
            {
        _audit(
            "t",
            "retention.sessions_revoked_after_restore",
            "NULL",
            "NULL",
            "pg_catalog.jsonb_build_object('count', n)",
        )
    };
        END IF;
        RETURN n;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Replay (after a restore): a document deleted after the backup is deleted again, with its
    # original time and attribution and no later eligibility than it had.
    f"""
    CREATE FUNCTION public.nexus_retention_reapply_document_deletion(
        p_document uuid, p_deleted_at timestamptz, p_by_type text, p_by_user uuid,
        p_by_key uuid, p_eligible_at timestamptz)
    RETURNS text
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        d public.documents;
        by_type text := p_by_type;
        by_user uuid := p_by_user;
        by_key uuid := p_by_key;
    BEGIN
        SELECT * INTO d FROM public.documents AS x
         WHERE x.tenant_id = t AND x.id = p_document FOR UPDATE;
        IF NOT FOUND THEN
            RETURN 'missing';
        END IF;
        IF d.deleted_at IS NULL THEN
            -- The deleter may postdate the backup: fall back to the creator's attribution.
            IF (by_type = 'user' AND NOT EXISTS (SELECT 1 FROM public.users WHERE id = by_user))
               OR (by_type = 'api_key' AND NOT EXISTS (
                   SELECT 1 FROM public.api_keys WHERE tenant_id = t AND id = by_key))
               OR by_type IS NULL OR by_type NOT IN ('user', 'api_key') THEN
                by_type := d.created_by_type;
                by_user := d.created_by_user_id;
                by_key := d.created_by_api_key_id;
            END IF;
            UPDATE public.documents
               SET deleted_at = least(p_deleted_at, pg_catalog.clock_timestamp()),
                   deleted_by_type = by_type,
                   deleted_by_user_id = CASE WHEN by_type = 'user' THEN by_user END,
                   deleted_by_api_key_id = CASE WHEN by_type = 'api_key' THEN by_key END
             WHERE tenant_id = t AND id = p_document;
        END IF;
        IF p_eligible_at IS NOT NULL THEN
            UPDATE public.retention_document_purges AS s
               SET eligible_at = greatest(s.deleted_at + interval '1 day',
                                          least(s.eligible_at, p_eligible_at))
             WHERE s.tenant_id = t AND s.document_id = p_document AND s.completed_at IS NULL;
        END IF;
        RETURN CASE WHEN d.deleted_at IS NULL THEN 'reapplied' ELSE 'already_deleted' END;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Replay: a document purged after the backup is due again at once (the sweep purges it,
    # bytes and vectors included, unless a hold now applies).
    f"""
    CREATE FUNCTION public.nexus_retention_reapply_document_purge(p_document uuid)
    RETURNS text
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        s public.retention_document_purges;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.documents AS d
                       WHERE d.tenant_id = t AND d.id = p_document) THEN
            RETURN 'missing';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM public.documents AS d
                       WHERE d.tenant_id = t AND d.id = p_document
                         AND d.deleted_at IS NOT NULL) THEN
            RETURN 'not_deleted';
        END IF;
        INSERT INTO public.retention_document_purges
            (document_id, tenant_id, deleted_at, eligible_at, grace_days)
        SELECT d.id, d.tenant_id, d.deleted_at, d.deleted_at + interval '1 day', 1
          FROM public.documents AS d WHERE d.tenant_id = t AND d.id = p_document
        ON CONFLICT (document_id) DO NOTHING;
        SELECT * INTO s FROM public.retention_document_purges AS r
         WHERE r.tenant_id = t AND r.document_id = p_document FOR UPDATE;
        IF s.completed_at IS NOT NULL THEN
            RETURN 'already_purged';
        END IF;
        UPDATE public.retention_document_purges
           SET eligible_at = greatest(deleted_at + interval '1 day',
                                      least(eligible_at, pg_catalog.clock_timestamp())),
               next_attempt_at = NULL
         WHERE tenant_id = t AND document_id = p_document;
        RETURN 'due';
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Replay: a conversation deleted after the backup is deleted again.
    f"""
    CREATE FUNCTION public.nexus_retention_reapply_conversation_deletion(p_conversation uuid)
    RETURNS text
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        deleted timestamptz;
    BEGIN
        SELECT c.deleted_at INTO deleted FROM public.conversations AS c
         WHERE c.tenant_id = t AND c.id = p_conversation FOR UPDATE;
        IF NOT FOUND THEN
            RETURN 'missing';
        END IF;
        IF deleted IS NOT NULL THEN
            RETURN 'already_deleted';
        END IF;
        UPDATE public.conversations SET deleted_at = pg_catalog.clock_timestamp()
         WHERE tenant_id = t AND id = p_conversation;
        RETURN 'reapplied';
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Erasure, step 1 (platform context): the workspaces a user belongs or belonged to.
    f"""
    CREATE FUNCTION public.nexus_retention_user_tenants(p_user uuid)
    RETURNS TABLE (tenant_id uuid, active boolean)
    {_DEFINER} AS $fn$
    BEGIN
        PERFORM public.nexus_retention_require_platform();
        PERFORM pg_catalog.set_config('app.user_id', p_user::text, true);
        RETURN QUERY
        SELECT m.tenant_id, bool_or(m.status = 'active') FROM public.memberships AS m
         WHERE m.user_id = p_user GROUP BY m.tenant_id ORDER BY m.tenant_id;
        PERFORM pg_catalog.set_config('app.user_id', '', true);
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Erasure, step 2 (per workspace): the user's own conversations, unless held.
    f"""
    CREATE FUNCTION public.nexus_retention_purge_user_conversations(
        p_intent uuid, p_user uuid, p_process text)
    RETURNS integer
    {_DEFINER} AS $fn$
    DECLARE
        t uuid := public.nexus_retention_tenant();
        intent_v jsonb := public.nexus_retention_intent_payload(p_intent, NULL, 'user', p_user);
        c record;
        n_messages integer;
        total integer := 0;
    BEGIN
        PERFORM public.nexus_retention_lock(t);
        IF public.nexus_retention_held(t, NULL, p_user) THEN
            RAISE EXCEPTION 'the user is under a legal hold in this workspace'
                USING ERRCODE = 'NXR02';
        END IF;
        IF EXISTS (SELECT 1 FROM public.memberships AS m
                   WHERE m.tenant_id = t AND m.user_id = p_user AND m.status = 'active') THEN
            RAISE EXCEPTION 'the user is still an active member' USING ERRCODE = 'NXR04';
        END IF;
        FOR c IN SELECT x.id FROM public.conversations AS x
                  WHERE x.tenant_id = t AND x.user_id = p_user FOR UPDATE
        LOOP
            DELETE FROM public.conversation_messages
             WHERE tenant_id = t AND conversation_id = c.id;
            GET DIAGNOSTICS n_messages = ROW_COUNT;
            DELETE FROM public.conversations WHERE tenant_id = t AND id = c.id;
            {
        _log(
            "t",
            "conversation",
            "c.id",
            "'user_erasure'",
            "NULL",
            "pg_catalog.jsonb_build_object('messages', n_messages)",
        )
    };
            total := total + 1;
        END LOOP;
        {
        _audit(
            "t",
            "retention.user_content_purged",
            "'user'",
            "p_user::text",
            "pg_catalog.jsonb_build_object('conversations', total)",
        )
    };
        RETURN total;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    # Erasure, step 3 (platform context): pseudonymise the user. The id stays, so audit rows,
    # approvals and documents still resolve; the e-mail, name and password are replaced.
    f"""
    CREATE FUNCTION public.nexus_retention_pseudonymise_user(
        p_intent uuid, p_user uuid, p_process text)
    RETURNS jsonb
    {_DEFINER} AS $fn$
    DECLARE
        u record;
        held_in uuid;
        intent_v jsonb;
    BEGIN
        PERFORM public.nexus_retention_require_platform();
        intent_v := public.nexus_retention_intent_payload(p_intent, NULL, 'user', p_user);
        SELECT h.tenant_id INTO held_in FROM public.legal_holds AS h
         WHERE h.scope = 'user' AND h.user_id = p_user AND h.released_at IS NULL LIMIT 1;
        IF FOUND THEN
            RAISE EXCEPTION 'the user is under a legal hold' USING ERRCODE = 'NXR02';
        END IF;
        PERFORM pg_catalog.set_config('app.user_id', p_user::text, true);
        SELECT x.id, x.is_platform_admin, x.email INTO u FROM public.users AS x
         WHERE x.id = p_user FOR UPDATE;
        IF NOT FOUND THEN
            PERFORM pg_catalog.set_config('app.user_id', '', true);
            RETURN '{{"status": "missing"}}'::jsonb;
        END IF;
        IF u.is_platform_admin THEN
            RAISE EXCEPTION 'a platform administrator cannot be erased' USING ERRCODE = 'NXR04';
        END IF;
        IF EXISTS (SELECT 1 FROM public.memberships AS m
                   WHERE m.user_id = p_user AND m.status = 'active') THEN
            RAISE EXCEPTION 'remove the user from every workspace first' USING ERRCODE = 'NXR04';
        END IF;
        IF u.email::text = 'erased-' || p_user::text || '@erased.invalid' THEN
            PERFORM pg_catalog.set_config('app.user_id', '', true);
            RETURN '{{"status": "already_erased"}}'::jsonb;
        END IF;
        UPDATE public.users
           SET email = 'erased-' || p_user::text || '@erased.invalid', full_name = '',
               password_hash = NULL, status = 'disabled'
         WHERE id = p_user;
        PERFORM pg_catalog.set_config('app.user_id', '', true);
        {_log("NULL", "user", "p_user", "'user_erasure'", "NULL", "'{}'::jsonb")};
        {_audit("NULL", "retention.user_pseudonymised", "'user'", "p_user::text", "'{}'::jsonb")};
        RETURN '{{"status": "pseudonymised"}}'::jsonb;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
]

DEFINER_FUNCTIONS = (
    "nexus_retention_schedule_document()",
    "nexus_retention_tenants()",
    "nexus_retention_policy()",
    "nexus_retention_schedule_missing(integer)",
    "nexus_retention_due_documents(integer)",
    "nexus_retention_claim_document(uuid)",
    "nexus_retention_record_document_step(uuid, text)",
    "nexus_retention_fail_document(uuid, text)",
    "nexus_retention_finish_document(uuid, text, jsonb)",
    "nexus_retention_purge_conversations(uuid, integer, text)",
    "nexus_retention_purge_agent_runs(uuid, integer, text)",
    "nexus_retention_redact_eval_answers(uuid, integer, text)",
    "nexus_retention_purge_audit(uuid, integer, text)",
    "nexus_retention_failed_login_batch(integer)",
    "nexus_retention_pseudonymise_failed_logins(uuid[], text[], text)",
    "nexus_retention_report()",
    "nexus_retention_intent_open(text, uuid)",
    "nexus_retention_intent_durable(uuid)",
    "nexus_retention_intent_restore(uuid, text, uuid, jsonb)",
    "nexus_retention_outbox_claim(integer)",
    "nexus_retention_outbox_done(bigint[])",
    "nexus_retention_ledger_conversation()",
    "nexus_retention_ledger_api_key()",
    "nexus_retention_ledger_membership()",
    "nexus_retention_ledger_purge()",
    "nexus_retention_reapply_api_key_revocation(uuid)",
    "nexus_retention_revoke_sessions()",
    "nexus_retention_reapply_document_deletion(uuid, timestamptz, text, uuid, uuid, timestamptz)",
    "nexus_retention_reapply_document_purge(uuid)",
    "nexus_retention_reapply_conversation_deletion(uuid)",
    "nexus_retention_user_tenants(uuid)",
    "nexus_retention_purge_user_conversations(uuid, uuid, text)",
    "nexus_retention_pseudonymise_user(uuid, uuid, text)",
)
TRIGGER_FUNCTIONS = (
    "nexus_retention_schedule_document()", "nexus_retention_ledger_conversation()",
    "nexus_retention_ledger_api_key()", "nexus_retention_ledger_membership()",
    "nexus_retention_ledger_purge()",
)  # fmt: skip
# Every definer function except the trigger functions is callable by nexus_purge, and only by it.
PURGE_CALLABLE = tuple(f for f in DEFINER_FUNCTIONS if f not in TRIGGER_FUNCTIONS)

_SCHEDULE_TRIGGERS = [
    "CREATE TRIGGER trg_documents_retention_schedule AFTER UPDATE OF deleted_at "
    "ON public.documents FOR EACH ROW "
    "WHEN (OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL) "
    "EXECUTE FUNCTION public.nexus_retention_schedule_document()",
    "CREATE TRIGGER trg_conversations_retention_ledger AFTER UPDATE OF deleted_at "
    "ON public.conversations FOR EACH ROW "
    "WHEN (OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL) "
    "EXECUTE FUNCTION public.nexus_retention_ledger_conversation()",
    "CREATE TRIGGER trg_api_keys_retention_ledger AFTER UPDATE OF revoked_at "
    "ON public.api_keys FOR EACH ROW "
    "WHEN (OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL) "
    "EXECUTE FUNCTION public.nexus_retention_ledger_api_key()",
    "CREATE TRIGGER trg_memberships_retention_ledger AFTER UPDATE OF status "
    "ON public.memberships FOR EACH ROW "
    "WHEN (OLD.status = 'active' AND NEW.status = 'revoked') "
    "EXECUTE FUNCTION public.nexus_retention_ledger_membership()",
    "CREATE TRIGGER trg_retention_purge_log_ledger AFTER INSERT "
    "ON public.retention_purge_log FOR EACH ROW "
    "WHEN (NEW.record_id IS NOT NULL "
    "AND NEW.data_class IN ('document', 'conversation', 'agent_run', 'user')) "
    "EXECUTE FUNCTION public.nexus_retention_ledger_purge()",
]

# ------------------------------------------------------------------- policies and grants

_R = "nexus_retention"
_TENANT_TABLES_DELETE = (
    "document_chunks", "document_ingestions", "document_ingestion_progress", "document_trust",
    "document_screening_history", "document_judge_verdicts", "conversation_messages",
    "agent_run_events", "agent_runs", "approval_requests",
)  # fmt: skip

_POLICIES = [
    # New tables: the runtime role reads its workspace's settings; owners write them.
    f"CREATE POLICY tenant_retention_settings_app_select ON public.tenant_retention_settings "
    f"FOR SELECT TO nexus_app USING (tenant_id = {_CTX})",
    f"CREATE POLICY tenant_retention_settings_app_insert ON public.tenant_retention_settings "
    f"FOR INSERT TO nexus_app WITH CHECK (tenant_id = {_CTX} "
    f"AND updated_by = public.nexus_ctx_user() AND public.nexus_retention_is_owner())",
    f"CREATE POLICY tenant_retention_settings_app_update ON public.tenant_retention_settings "
    f"FOR UPDATE TO nexus_app USING (tenant_id = {_CTX} AND public.nexus_retention_is_owner()) "
    f"WITH CHECK (tenant_id = {_CTX} AND updated_by = public.nexus_ctx_user() "
    f"AND public.nexus_retention_is_owner())",
    f"CREATE POLICY tenant_retention_settings_retention ON public.tenant_retention_settings "
    f"FOR SELECT TO {_R} USING (tenant_id = {_CTX})",
    # Legal holds: operators (migration credentials) manage them; retention reads its workspace's
    # (and, in the platform context, all of them: user erasure checks every workspace).
    "CREATE POLICY legal_holds_operator ON public.legal_holds FOR ALL TO nexus_owner "
    "USING (true) WITH CHECK (true)",
    f"CREATE POLICY legal_holds_retention ON public.legal_holds FOR SELECT TO {_R} "
    f"USING (tenant_id = {_CTX} OR public.nexus_retention_platform())",
    f"CREATE POLICY retention_document_purges_retention ON public.retention_document_purges "
    f"FOR ALL TO {_R} USING (tenant_id = {_CTX}) WITH CHECK (tenant_id = {_CTX})",
    "CREATE POLICY retention_document_purges_operator ON public.retention_document_purges "
    "FOR SELECT TO nexus_owner USING (true)",
    f"CREATE POLICY retention_purge_log_retention_select ON public.retention_purge_log "
    f"FOR SELECT TO {_R} USING (tenant_id = {_CTX} "
    f"OR (tenant_id IS NULL AND public.nexus_retention_platform()))",
    f"CREATE POLICY retention_purge_log_retention_insert ON public.retention_purge_log "
    f"FOR INSERT TO {_R} WITH CHECK (tenant_id = {_CTX} "
    f"OR (tenant_id IS NULL AND public.nexus_retention_platform()))",
    "CREATE POLICY retention_purge_log_operator ON public.retention_purge_log "
    "FOR SELECT TO nexus_owner USING (true)",
    # Existing tables: the retention role reaches only the transaction's workspace.
    f"CREATE POLICY documents_retention ON public.documents FOR ALL TO {_R} "
    f"USING (tenant_id = {_CTX}) WITH CHECK (tenant_id = {_CTX})",
    f"CREATE POLICY conversations_retention ON public.conversations FOR ALL TO {_R} "
    f"USING (tenant_id = {_CTX}) WITH CHECK (tenant_id = {_CTX})",
    f"CREATE POLICY eval_results_retention ON public.eval_results FOR ALL TO {_R} "
    f"USING (tenant_id = {_CTX}) WITH CHECK (tenant_id = {_CTX})",
    f"CREATE POLICY eval_runs_retention ON public.eval_runs FOR SELECT TO {_R} "
    f"USING (tenant_id = {_CTX})",
    f"CREATE POLICY api_keys_retention ON public.api_keys FOR ALL TO {_R} "
    f"USING (tenant_id = {_CTX}) WITH CHECK (tenant_id = {_CTX})",
    # The ledger outbox: queued by the definer triggers in any context; read and drained only in
    # the platform context.
    f"CREATE POLICY retention_ledger_outbox_retention ON public.retention_ledger_outbox "
    f"FOR ALL TO {_R} USING (public.nexus_retention_platform()) WITH CHECK (true)",
    "CREATE POLICY retention_ledger_outbox_operator ON public.retention_ledger_outbox "
    "FOR SELECT TO nexus_owner USING (true)",
    # Purge intents: written in their own scope (workspace, or the platform for erasure and
    # tenant-less audit rows); platform intents (user erasure) are readable from a workspace.
    f"CREATE POLICY retention_purge_intents_retention ON public.retention_purge_intents "
    f"FOR ALL TO {_R} USING (tenant_id IS NULL OR tenant_id = {_CTX}) "
    f"WITH CHECK (coalesce(tenant_id, {_NIL}) = {_CTX})",
    "CREATE POLICY retention_purge_intents_operator ON public.retention_purge_intents "
    "FOR SELECT TO nexus_owner USING (true)",
    # Tenant ids only, for the sweep's iteration (column grant: id).
    f"CREATE POLICY tenants_retention ON public.tenants FOR SELECT TO {_R} USING (true)",
    # Audit: deletion and redaction of the workspace's rows, or tenant-less rows in the platform
    # context; and the retention events themselves.
    f"CREATE POLICY audit_log_retention_select ON public.audit_log FOR SELECT TO {_R} "
    f"USING (tenant_id IS NULL AND public.nexus_retention_platform())",
    f"CREATE POLICY audit_log_retention_delete ON public.audit_log FOR DELETE TO {_R} "
    f"USING (tenant_id = {_CTX} OR (tenant_id IS NULL AND public.nexus_retention_platform()))",
    f"CREATE POLICY audit_log_retention_update ON public.audit_log FOR UPDATE TO {_R} "
    f"USING (tenant_id IS NULL AND public.nexus_retention_platform()) "
    f"WITH CHECK (tenant_id IS NULL AND public.nexus_retention_platform())",
    f"CREATE POLICY audit_log_retention_insert ON public.audit_log FOR INSERT TO {_R} "
    f"WITH CHECK (tenant_id = {_CTX} OR (tenant_id IS NULL AND public.nexus_retention_platform()))",
] + [
    f"CREATE POLICY {t}_retention ON public.{t} FOR ALL TO {_R} "
    f"USING (tenant_id = {_CTX}) WITH CHECK (tenant_id = {_CTX})"
    for t in _TENANT_TABLES_DELETE
]

_RETENTION_POLICIES = [
    ("tenant_retention_settings", "tenant_retention_settings_app_select"),
    ("tenant_retention_settings", "tenant_retention_settings_app_insert"),
    ("tenant_retention_settings", "tenant_retention_settings_app_update"),
    ("tenant_retention_settings", "tenant_retention_settings_retention"),
    ("legal_holds", "legal_holds_operator"),
    ("legal_holds", "legal_holds_retention"),
    ("retention_document_purges", "retention_document_purges_retention"),
    ("retention_document_purges", "retention_document_purges_operator"),
    ("retention_purge_log", "retention_purge_log_retention_select"),
    ("retention_purge_log", "retention_purge_log_retention_insert"),
    ("retention_purge_log", "retention_purge_log_operator"),
    ("documents", "documents_retention"),
    ("conversations", "conversations_retention"),
    ("eval_results", "eval_results_retention"),
    ("eval_runs", "eval_runs_retention"),
    ("api_keys", "api_keys_retention"),
    ("retention_ledger_outbox", "retention_ledger_outbox_retention"),
    ("retention_ledger_outbox", "retention_ledger_outbox_operator"),
    ("retention_purge_intents", "retention_purge_intents_retention"),
    ("retention_purge_intents", "retention_purge_intents_operator"),
    ("tenants", "tenants_retention"),
    ("audit_log", "audit_log_retention_select"),
    ("audit_log", "audit_log_retention_delete"),
    ("audit_log", "audit_log_retention_update"),
    ("audit_log", "audit_log_retention_insert"),
] + [(t, f"{t}_retention") for t in _TENANT_TABLES_DELETE]

_GRANTS = [
    # Cancel the bootstrap default privileges on the new tables.
    *(
        f"REVOKE ALL ON public.{t} FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger"
        for t in _NEW_TABLES
    ),
    # Runtime role: read its workspace's settings; owners insert/update the values (RLS).
    "GRANT SELECT ON public.tenant_retention_settings TO nexus_app",
    "GRANT INSERT (tenant_id, deleted_document_grace_days, conversation_days, agent_run_days, "
    "eval_answer_days, audit_days, updated_by) ON public.tenant_retention_settings TO nexus_app",
    "GRANT UPDATE (deleted_document_grace_days, conversation_days, agent_run_days, "
    "eval_answer_days, audit_days, updated_by) ON public.tenant_retention_settings TO nexus_app",
    # The retention definer role: exactly what the purge functions do.
    f"GRANT SELECT ON public.tenant_retention_settings, public.legal_holds TO {_R}",
    f"GRANT SELECT, INSERT, UPDATE ON public.retention_document_purges TO {_R}",
    f"GRANT SELECT, INSERT ON public.retention_purge_log TO {_R}",
    f"GRANT SELECT, UPDATE (filename, content_sha256, purged_at, deleted_at, deleted_by_type, "
    f"deleted_by_user_id, deleted_by_api_key_id) ON public.documents TO {_R}",
    *(f"GRANT SELECT, DELETE ON public.{t} TO {_R}" for t in _TENANT_TABLES_DELETE),
    f"GRANT SELECT, DELETE, UPDATE (deleted_at) ON public.conversations TO {_R}",
    f"GRANT SELECT, UPDATE (answer, answer_redacted_at) ON public.eval_results TO {_R}",
    f"GRANT SELECT ON public.eval_runs, public.memberships, public.roles TO {_R}",
    f"GRANT SELECT (id, tenant_id, revoked_at), UPDATE (revoked_at) ON public.api_keys TO {_R}",
    f"GRANT SELECT (id, tenant_id, revoked_at), UPDATE (revoked_at, revoked_reason) "
    f"ON public.auth_sessions TO {_R}",
    # Closure A.3: a purge ends an unfinished run that holds copies of the document's text.
    f"GRANT UPDATE (status, error_code, checkpoint) ON public.agent_runs TO {_R}",
    f"GRANT UPDATE (status, arguments, outcome_result) ON public.approval_requests TO {_R}",
    f"GRANT INSERT (id, tenant_id, run_id, type, payload) ON public.agent_run_events TO {_R}",
    # The ledger outbox (UPDATE only so the drain can lock its rows).
    f"GRANT SELECT, INSERT (tenant_id, kind, record_id, at, data), UPDATE (data), DELETE "
    f"ON public.retention_ledger_outbox TO {_R}",
    f"GRANT USAGE ON SEQUENCE public.retention_ledger_outbox_id_seq TO {_R}",
    "REVOKE ALL ON SEQUENCE public.retention_ledger_outbox_id_seq FROM nexus_app",
    "GRANT SELECT ON public.retention_ledger_outbox TO nexus_owner",
    f"GRANT SELECT, INSERT, DELETE, UPDATE (durable_at, source) "
    f"ON public.retention_purge_intents TO {_R}",
    "GRANT SELECT ON public.retention_purge_intents TO nexus_owner",
    f"GRANT SELECT (id) ON public.tenants TO {_R}",
    f"GRANT SELECT, UPDATE (email, full_name, password_hash, status) ON public.users TO {_R}",
    f"GRANT SELECT, DELETE, UPDATE (details) ON public.audit_log TO {_R}",
    f"GRANT INSERT (id, tenant_id, actor_type, action, resource_type, resource_id, outcome, "
    f"details) ON public.audit_log TO {_R}",
    # Operators read the schedule and the purge record (status, downgrade preflight).
    "GRANT SELECT ON public.retention_document_purges, public.retention_purge_log TO nexus_owner",
]

_REVOKE_EXISTING = [
    f"REVOKE ALL ON public.{t} FROM {_R}"
    for t in (
        *_TENANT_TABLES_DELETE, "documents", "conversations", "eval_results", "eval_runs",
        "memberships", "roles", "api_keys", "tenants", "users", "audit_log", "auth_sessions",
    )
]  # fmt: skip


def upgrade() -> None:
    op.execute(_PREFLIGHT)
    for ddl in (_SETTINGS, _HOLDS, _SCHEDULE, _LOG, _OUTBOX, _INTENTS, *_COLUMNS, *_INDEXES):
        op.execute(ddl)
    for table in _NEW_TABLES:
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
    for ddl in (*_HELPERS, *_GUARDS, _SOFT_DELETE_0028, *_DEFINERS):
        op.execute(ddl)
    for ddl in _trigger_changes():
        op.execute(ddl)
    # Created while nexus_owner still owns (and may execute) the trigger function.
    for ddl in _SCHEDULE_TRIGGERS:
        op.execute(ddl)
    for ddl in _POLICIES:
        op.execute(ddl)
    for ddl in _GRANTS:
        op.execute(ddl)
    # Invoker helpers and guards: internal plumbing. The retention role evaluates the helpers
    # inside its functions and policies; nexus_app evaluates the owner check in its policies.
    for signature in (*HELPER_FUNCTIONS, *GUARD_FUNCTIONS):
        op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC, nexus_app")
    for signature in HELPER_FUNCTIONS:
        op.execute(f"GRANT EXECUTE ON FUNCTION public.{signature} TO {_R}")
    op.execute("GRANT EXECUTE ON FUNCTION public.nexus_retention_is_owner() TO nexus_app")
    op.execute("GRANT EXECUTE ON FUNCTION public.nexus_retention_lock_key(uuid) TO nexus_owner")
    # Re-own the definer functions (needs SET ROLE on the new owner and, for these statements
    # only, CREATE on the schema for it).
    op.execute(f"GRANT CREATE ON SCHEMA public TO {_R}")
    for signature in DEFINER_FUNCTIONS:
        op.execute(f"ALTER FUNCTION public.{signature} OWNER TO {_R}")
    op.execute(f"REVOKE CREATE ON SCHEMA public FROM {_R}")
    # Definer functions: only their owner may change their ACL.
    op.execute(f"SET ROLE {_R}")
    for signature in DEFINER_FUNCTIONS:
        op.execute(
            f"REVOKE ALL ON FUNCTION public.{signature} "
            "FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger, nexus_owner"
        )
    for signature in PURGE_CALLABLE:
        op.execute(f"GRANT EXECUTE ON FUNCTION public.{signature} TO nexus_purge")
    op.execute("RESET ROLE")


_DOWNGRADE_PREFLIGHT = """
DO $pre$
BEGIN
    IF coalesce(current_setting('nexus.retention_downgrade', true), '') <> 'allow'
       AND (EXISTS (SELECT 1 FROM public.retention_purge_log)
            OR EXISTS (SELECT 1 FROM public.legal_holds WHERE released_at IS NULL)) THEN
        RAISE EXCEPTION 'refusing to downgrade 0028: purge records or active legal holds exist '
            '(they are what a restore needs to re-apply deletions). Export them first, then set '
            'nexus.retention_downgrade = ''allow'' to proceed.';
    END IF;
END
$pre$
"""


def downgrade() -> None:
    op.execute(_DOWNGRADE_PREFLIGHT)
    for ddl in _trigger_restore():
        op.execute(ddl)
    op.execute(_SOFT_DELETE_0013)
    for table, policy in _RETENTION_POLICIES:
        op.execute(f"DROP POLICY IF EXISTS {policy} ON public.{table}")
    for ddl in _REVOKE_EXISTING:
        op.execute(ddl)
    for table in reversed(_NEW_TABLES):
        op.execute(f"DROP TABLE IF EXISTS public.{table}")
    # Purged data is not restored: tombstoned documents stay deleted, redacted answers stay empty.
    op.execute("ALTER TABLE public.documents DROP CONSTRAINT IF EXISTS ck_documents_purged")
    op.execute("ALTER TABLE public.documents DROP COLUMN IF EXISTS purged_at")
    op.execute("ALTER TABLE public.eval_results DROP CONSTRAINT IF EXISTS ck_eval_results_redacted")
    op.execute("ALTER TABLE public.eval_results DROP COLUMN IF EXISTS answer_redacted_at")
    for index in (
        "ix_conversations_retention", "ix_agent_runs_retention", "ix_eval_results_retention",
        "ix_audit_log_failed_login_email",
    ):  # fmt: skip
        op.execute(f"DROP INDEX IF EXISTS public.{index}")
    op.execute(f"SET ROLE {_R}")  # only the owner may drop (membership is SET, not INHERIT)
    for signature in DEFINER_FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS public.{signature}")
    op.execute("RESET ROLE")
    for signature in (*GUARD_FUNCTIONS, *HELPER_FUNCTIONS):
        op.execute(f"DROP FUNCTION IF EXISTS public.{signature}")
