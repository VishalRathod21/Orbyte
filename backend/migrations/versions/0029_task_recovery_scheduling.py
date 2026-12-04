"""Lost-message recovery and durable scheduling (Milestone 5).

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-01

Migrations 0001-0028 are untouched. This adds:

* ``task_recovery``: one row per stranded database task the reconciler acted on (an agent run,
  evaluation run or document ingestion whose broker message was lost): attempts, backoff, the
  state fingerprint it acted on, the last outcome and the terminal or resolved time. Tenant-scoped
  (RLS); the runtime role may insert and update it in its own workspace, never delete.
* ``scheduled_jobs`` / ``scheduled_job_runs``: the durable schedule. Beat only publishes a tick;
  the tick claims due jobs here. One row per execution (``claimed -> published -> running ->
  succeeded | failed``, or ``lost`` / ``abandoned`` when its lease lapses). A partial unique index
  allows at most one active run per job: a second scheduler can never claim the same job twice.
  No runtime-role table privilege at all: only the functions below.
* ``nexus_recovery_state(tenant, kind, target)`` (SECURITY INVOKER): the state fingerprint of one
  candidate, or NULL when it is no longer in that kind's state. The runtime role calls it in the
  candidate's workspace (RLS applies) to re-check a candidate under the domain row's lock.
* SECURITY DEFINER functions, owned by the NOLOGIN role ``nexus_dispatch`` and executable only by
  ``nexus_app``, each refusing outside the platform context (the nil tenant id, no user):

  - ``nexus_recovery_scan``: at most ``p_limit`` candidates across workspaces (ids, kind and
    fingerprint only, never content), oldest first, skipping targets in backoff;
  - ``nexus_recovery_resolve``: marks recovery rows whose target made progress as resolved, and
    prunes settled rows after 30 days;
  - ``nexus_schedule_claim``: syncs job definitions, expires lapsed leases, and claims due jobs
    (``FOR UPDATE SKIP LOCKED``) with bounded catch-up: one run however many intervals were
    missed, the skipped ones counted in ``missed_runs``;
  - ``nexus_schedule_mark``: the guarded run transitions (a late or duplicate job message gets
    ``false`` and must do nothing);
  - ``nexus_schedule_status``: the jobs and their recent runs, for operators.

* Partial indexes for the scan on ``agent_runs``, ``eval_runs`` and ``document_ingestions``.

``nexus_dispatch`` reads only the columns the scan needs (no input, output, content or answers),
deletes only settled rows of its own two tables, and is held to the same role invariants as the
other definer roles. ``deploy/postgres/bootstrap.sql`` creates it; re-run it before upgrading.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_D = "nexus_dispatch"
_NIL = "'00000000-0000-0000-0000-000000000000'::uuid"
_DEFINER = "LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
_KINDS = "('agent_queued', 'agent_stale', 'eval_queued', 'eval_stale', 'doc_pending', 'doc_stale')"

_PRECHECK = f"""
DO $check$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{_D}') THEN
        RAISE EXCEPTION 'migration 0029 requires the role {_D} (re-run bootstrap.sql)';
    END IF;
    IF NOT pg_catalog.pg_has_role(current_user, '{_D}', 'SET') THEN
        RAISE EXCEPTION 'the migration role must be able to SET ROLE {_D}';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{_D}'
               AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb
                    OR rolinherit OR rolreplication)) THEN
        RAISE EXCEPTION 'the role {_D} must be NOLOGIN without elevated attributes '
                        '(re-run bootstrap.sql)';
    END IF;
    -- It is a member of nothing, and only the migration role may SET ROLE to it (never
    -- inheriting it, never administering it): nobody else can reach its privileges.
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m
                WHERE m.member = '{_D}'::regrole
                   OR (m.roleid = '{_D}'::regrole
                       AND (m.member <> current_user::text::regrole OR m.inherit_option
                            OR m.admin_option))) THEN
        RAISE EXCEPTION 'the role {_D} has unsafe memberships (re-run bootstrap.sql)';
    END IF;
    IF NOT pg_catalog.has_schema_privilege('{_D}', 'public', 'USAGE')
       OR pg_catalog.has_schema_privilege('{_D}', 'public', 'CREATE') THEN
        RAISE EXCEPTION 'the role {_D} has the wrong schema grants in this database '
                        '(re-run bootstrap.sql)';
    END IF;
END
$check$
"""  # noqa: S608 - fixed SQL fragments only, no external input

_TABLES = [
    f"""
    CREATE TABLE public.task_recovery (
        tenant_id        uuid NOT NULL REFERENCES public.tenants (id),
        kind             text NOT NULL CHECK (kind IN {_KINDS}),
        target_id        uuid NOT NULL,
        fingerprint      text NOT NULL CHECK (char_length(fingerprint) BETWEEN 1 AND 200),
        attempts         integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 1000),
        total_attempts   integer NOT NULL DEFAULT 0 CHECK (total_attempts BETWEEN 0 AND 100000),
        deferrals        integer NOT NULL DEFAULT 0 CHECK (deferrals >= 0),
        first_seen_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
        last_attempt_at  timestamptz NULL,
        next_attempt_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
        last_outcome     text NULL CHECK (last_outcome ~ '^[a-z][a-z0-9_]{{0,63}}$'),
        terminal_at      timestamptz NULL,
        resolved_at      timestamptz NULL,
        updated_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (tenant_id, kind, target_id)
    )
    """,
    "CREATE INDEX ix_task_recovery_open ON public.task_recovery (next_attempt_at) "
    "WHERE resolved_at IS NULL AND terminal_at IS NULL",
    """
    CREATE TABLE public.scheduled_jobs (
        name                 text PRIMARY KEY CHECK (name ~ '^[a-z][a-z0-9-]{0,63}$'),
        task                 text NOT NULL CHECK (task ~ '^nexus\\.[a-z0-9_.]{1,120}$'),
        interval_seconds     integer NOT NULL CHECK (interval_seconds BETWEEN 5 AND 604800),
        max_runtime_seconds  integer NOT NULL CHECK (max_runtime_seconds BETWEEN 30 AND 86400),
        enabled              boolean NOT NULL DEFAULT true,
        next_run_at          timestamptz NOT NULL,
        missed_runs          bigint NOT NULL DEFAULT 0 CHECK (missed_runs >= 0),
        last_run_id          uuid NULL,
        last_status          text NULL,
        last_finished_at     timestamptz NULL,
        created_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
        updated_at           timestamptz NOT NULL DEFAULT clock_timestamp()
    )
    """,
    """
    CREATE TABLE public.scheduled_job_runs (
        id             uuid PRIMARY KEY,
        job            text NOT NULL REFERENCES public.scheduled_jobs (name),
        scheduled_for  timestamptz NOT NULL,
        status         text NOT NULL CHECK (status IN
                           ('claimed', 'published', 'running', 'succeeded', 'failed', 'lost',
                            'abandoned')),
        claimed_by     text NOT NULL CHECK (char_length(claimed_by) BETWEEN 1 AND 200),
        claimed_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
        lease_until    timestamptz NOT NULL,
        published_at   timestamptz NULL,
        started_at     timestamptz NULL,
        finished_at    timestamptz NULL,
        catch_up       integer NOT NULL DEFAULT 0 CHECK (catch_up >= 0),
        error          text NULL CHECK (error ~ '^[A-Za-z][A-Za-z0-9_.]{0,63}$'),
        CONSTRAINT ck_scheduled_job_runs_finished CHECK (
            (status IN ('succeeded', 'failed', 'lost', 'abandoned')) = (finished_at IS NOT NULL))
    )
    """,
    # At most one active run per job: the hard guarantee behind duplicate-scheduler protection.
    "CREATE UNIQUE INDEX ux_scheduled_job_runs_active ON public.scheduled_job_runs (job) "
    "WHERE status IN ('claimed', 'published', 'running')",
    "CREATE INDEX ix_scheduled_job_runs_job ON public.scheduled_job_runs (job, claimed_at DESC)",
    "CREATE INDEX ix_scheduled_job_runs_finished ON public.scheduled_job_runs (finished_at) "
    "WHERE finished_at IS NOT NULL",
    # The scan's access paths (small partial indexes: only unsettled rows).
    "CREATE INDEX ix_agent_runs_unsettled ON public.agent_runs (created_at) "
    "WHERE status IN ('queued', 'running')",
    "CREATE INDEX ix_eval_runs_unsettled ON public.eval_runs (created_at) "
    "WHERE status IN ('queued', 'running')",
    "CREATE INDEX ix_document_ingestions_unsettled ON public.document_ingestions (updated_at) "
    "WHERE status IN ('pending', 'processing')",
]

_NEW_TABLES = ("task_recovery", "scheduled_jobs", "scheduled_job_runs")

# The fingerprint of one candidate: what the reconciler acted on. A changed fingerprint means the
# target made progress (the attempt count starts again). NULL: not in that kind's state any more.
_STATE = """
CREATE FUNCTION public.nexus_recovery_state(p_tenant uuid, p_kind text, p_target uuid)
RETURNS text
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
    SELECT CASE p_kind
        WHEN 'agent_queued' THEN (
            SELECT 'queued' FROM public.agent_runs r
             WHERE r.tenant_id = p_tenant AND r.id = p_target AND r.status = 'queued')
        WHEN 'agent_stale' THEN (
            SELECT 'running:' || r.step_count || ':'
                   || coalesce(to_char(r.heartbeat_at AT TIME ZONE 'UTC',
                                       'YYYYMMDDHH24MISSUS'), '-')
              FROM public.agent_runs r
             WHERE r.tenant_id = p_tenant AND r.id = p_target AND r.status = 'running')
        WHEN 'eval_queued' THEN (
            SELECT 'queued' FROM public.eval_runs e
             WHERE e.tenant_id = p_tenant AND e.id = p_target AND e.status = 'queued')
        WHEN 'eval_stale' THEN (
            SELECT 'running:' || (SELECT count(*) FROM public.eval_results x
                                   WHERE x.tenant_id = e.tenant_id AND x.run_id = e.id)
              FROM public.eval_runs e
             WHERE e.tenant_id = p_tenant AND e.id = p_target AND e.status = 'running')
        WHEN 'doc_pending' THEN (
            SELECT 'pending:' || i.attempts FROM public.document_ingestions i
             WHERE i.tenant_id = p_tenant AND i.document_id = p_target AND i.status = 'pending')
        WHEN 'doc_stale' THEN (
            SELECT 'processing:' || i.attempts || ':'
                   || to_char(i.updated_at AT TIME ZONE 'UTC', 'YYYYMMDDHH24MISSUS')
              FROM public.document_ingestions i
             WHERE i.tenant_id = p_tenant AND i.document_id = p_target
               AND i.status = 'processing')
    END
$fn$
"""

_REQUIRE_PLATFORM = f"""
CREATE FUNCTION public.nexus_dispatch_require_platform() RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    IF public.nexus_ctx_tenant() IS DISTINCT FROM {_NIL} OR public.nexus_ctx_user() IS NOT NULL THEN
        RAISE EXCEPTION 'task dispatch requires the platform context'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
END
$fn$
"""

_DEFINERS = [
    f"""
    CREATE FUNCTION public.nexus_recovery_scan(
        p_limit integer, p_agent_queued integer, p_agent_stale integer, p_eval_queued integer,
        p_eval_stale integer, p_doc_pending integer, p_doc_stale integer)
    RETURNS TABLE (kind text, tenant_id uuid, target_id uuid, fingerprint text,
                   since timestamptz)
    {_DEFINER} AS $fn$
    #variable_conflict use_column
    DECLARE
        lim integer := least(greatest(coalesce(p_limit, 100), 1), 1000);
        now_ timestamptz := clock_timestamp();
        t_aq timestamptz := now_ - make_interval(secs => greatest(coalesce(p_agent_queued, 0), 30));
        t_as timestamptz := now_ - make_interval(secs => greatest(coalesce(p_agent_stale, 0), 60));
        t_eq timestamptz := now_ - make_interval(secs => greatest(coalesce(p_eval_queued, 0), 30));
        t_es timestamptz := now_ - make_interval(secs => greatest(coalesce(p_eval_stale, 0), 300));
        t_dp timestamptz := now_ - make_interval(secs => greatest(coalesce(p_doc_pending, 0), 60));
        t_ds timestamptz := now_ - make_interval(secs => greatest(coalesce(p_doc_stale, 0), 300));
    BEGIN
        PERFORM public.nexus_dispatch_require_platform();
        RETURN QUERY
        WITH c AS (
            SELECT 'agent_queued'::text AS k, r.tenant_id AS t, r.id AS id, r.created_at AS s
              FROM public.agent_runs r
             WHERE r.status = 'queued' AND r.created_at < t_aq
            UNION ALL
            SELECT 'agent_stale', r.tenant_id, r.id, coalesce(r.heartbeat_at, r.created_at)
              FROM public.agent_runs r
             WHERE r.status = 'running' AND coalesce(r.heartbeat_at, r.created_at) < t_as
            UNION ALL
            SELECT 'eval_queued', e.tenant_id, e.id, e.created_at
              FROM public.eval_runs e
             WHERE e.status = 'queued' AND e.created_at < t_eq
            UNION ALL
            SELECT 'eval_stale', e.tenant_id, e.id, p.last
              FROM public.eval_runs e
             CROSS JOIN LATERAL (
                 SELECT greatest(coalesce(e.started_at, e.created_at), max(x.created_at)) AS last
                   FROM public.eval_results x
                  WHERE x.tenant_id = e.tenant_id AND x.run_id = e.id) p
             WHERE e.status = 'running' AND p.last < t_es
            UNION ALL
            SELECT 'doc_pending', i.tenant_id, i.document_id, i.updated_at
              FROM public.document_ingestions i
             WHERE i.status = 'pending' AND i.updated_at < t_dp
            UNION ALL
            SELECT 'doc_stale', i.tenant_id, i.document_id, i.updated_at
              FROM public.document_ingestions i
             WHERE i.status = 'processing' AND i.updated_at < t_ds
        ), f AS (
            SELECT c.k, c.t, c.id, c.s, public.nexus_recovery_state(c.t, c.k, c.id) AS fp
              FROM c JOIN public.tenants tn ON tn.id = c.t AND tn.status = 'active'
        )
        SELECT f.k, f.t, f.id, f.fp, f.s FROM f
         WHERE f.fp IS NOT NULL
           AND NOT EXISTS (
               SELECT 1 FROM public.task_recovery tr
                WHERE tr.tenant_id = f.t AND tr.kind = f.k AND tr.target_id = f.id
                  AND tr.fingerprint = f.fp AND tr.resolved_at IS NULL
                  -- A terminal record blocks only the stranding it ended. A target stranded
                  -- again afterwards (a failed ingestion retried by the user, whose message
                  -- is lost too) is a new candidate.
                  AND CASE WHEN tr.terminal_at IS NOT NULL THEN f.s <= tr.terminal_at
                           ELSE tr.next_attempt_at > now_ END)
         ORDER BY f.s, f.id
         LIMIT lim;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    f"""
    CREATE FUNCTION public.nexus_recovery_resolve() RETURNS integer
    {_DEFINER} AS $fn$
    DECLARE
        n integer;
    BEGIN
        PERFORM public.nexus_dispatch_require_platform();
        -- Resolved: the target left the stranded state, or made progress after the last attempt
        -- (a heartbeat, a scored case, a started ingestion attempt).
        UPDATE public.task_recovery tr
           SET resolved_at = clock_timestamp(), last_outcome = 'resolved',
               updated_at = clock_timestamp()
         WHERE tr.resolved_at IS NULL AND tr.terminal_at IS NULL
           AND tr.last_attempt_at IS NOT NULL
           AND CASE tr.kind
               WHEN 'agent_queued' THEN NOT EXISTS (
                   SELECT 1 FROM public.agent_runs r WHERE r.tenant_id = tr.tenant_id
                      AND r.id = tr.target_id AND r.status = 'queued')
               WHEN 'agent_stale' THEN NOT EXISTS (
                   SELECT 1 FROM public.agent_runs r WHERE r.tenant_id = tr.tenant_id
                      AND r.id = tr.target_id AND r.status = 'running'
                      AND coalesce(r.heartbeat_at, r.created_at) <= tr.last_attempt_at)
               WHEN 'eval_queued' THEN NOT EXISTS (
                   SELECT 1 FROM public.eval_runs e WHERE e.tenant_id = tr.tenant_id
                      AND e.id = tr.target_id AND e.status = 'queued')
               WHEN 'eval_stale' THEN NOT EXISTS (
                   SELECT 1 FROM public.eval_runs e WHERE e.tenant_id = tr.tenant_id
                      AND e.id = tr.target_id AND e.status = 'running'
                      AND NOT EXISTS (
                          SELECT 1 FROM public.eval_results x WHERE x.tenant_id = e.tenant_id
                             AND x.run_id = e.id AND x.created_at > tr.last_attempt_at))
               ELSE NOT EXISTS (
                   SELECT 1 FROM public.document_ingestions i
                    WHERE i.tenant_id = tr.tenant_id AND i.document_id = tr.target_id
                      AND i.status IN ('pending', 'processing')
                      AND i.attempts <= split_part(tr.fingerprint, ':', 2)::integer)
               END;
        GET DIAGNOSTICS n = ROW_COUNT;
        DELETE FROM public.task_recovery
         WHERE ctid IN (SELECT ctid FROM public.task_recovery
                         WHERE coalesce(resolved_at, terminal_at)
                               < clock_timestamp() - interval '30 days'
                         LIMIT 1000);
        RETURN n;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    f"""
    CREATE FUNCTION public.nexus_schedule_claim(
        p_jobs jsonb, p_owner text, p_dispatch_lease integer)
    RETURNS TABLE (run_id uuid, job text, task text, catch_up integer)
    {_DEFINER} AS $fn$
    #variable_conflict use_column
    DECLARE
        lease integer := least(greatest(coalesce(p_dispatch_lease, 120), 10), 3600);
        j record;
        skipped integer;
        rid uuid;
    BEGIN
        PERFORM public.nexus_dispatch_require_platform();
        IF jsonb_typeof(p_jobs) IS DISTINCT FROM 'array' OR jsonb_array_length(p_jobs) > 50 THEN
            RAISE EXCEPTION 'invalid job definitions' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        IF p_owner IS NULL OR char_length(p_owner) NOT BETWEEN 1 AND 200 THEN
            RAISE EXCEPTION 'invalid owner' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- 1. Definitions (from the deployment's settings). New jobs are due at once; a shortened
        --    interval takes effect at once; jobs no longer configured are disabled, not deleted.
        INSERT INTO public.scheduled_jobs AS s
               (name, task, interval_seconds, max_runtime_seconds, enabled, next_run_at)
        SELECT d.name, d.task, d.interval_seconds, d.max_runtime_seconds, true, clock_timestamp()
          FROM jsonb_to_recordset(p_jobs)
               AS d(name text, task text, interval_seconds integer, max_runtime_seconds integer)
        ON CONFLICT (name) DO UPDATE
           SET task = EXCLUDED.task, interval_seconds = EXCLUDED.interval_seconds,
               max_runtime_seconds = EXCLUDED.max_runtime_seconds, enabled = true,
               next_run_at = CASE WHEN NOT s.enabled THEN clock_timestamp()
                                  ELSE least(s.next_run_at, clock_timestamp()
                                             + make_interval(secs => EXCLUDED.interval_seconds))
                             END,
               updated_at = clock_timestamp()
         WHERE (s.task, s.interval_seconds, s.max_runtime_seconds, s.enabled)
               IS DISTINCT FROM (EXCLUDED.task, EXCLUDED.interval_seconds,
                                 EXCLUDED.max_runtime_seconds, true);
        UPDATE public.scheduled_jobs s SET enabled = false, updated_at = clock_timestamp()
         WHERE s.enabled AND s.name NOT IN (
               SELECT d.name FROM jsonb_to_recordset(p_jobs) AS d(name text));
        -- 2. Lapsed leases: a run never started is lost (its message never ran); a started run
        --    past its maximum runtime is abandoned. Either frees the job for a new run.
        WITH ended AS (
            UPDATE public.scheduled_job_runs r
               SET status = CASE WHEN r.status = 'running' THEN 'abandoned' ELSE 'lost' END,
                   finished_at = clock_timestamp()
             WHERE r.status IN ('claimed', 'published', 'running')
               AND r.lease_until < clock_timestamp()
            RETURNING r.id, r.job, r.status
        )
        UPDATE public.scheduled_jobs s
           SET last_run_id = e.id, last_status = e.status, last_finished_at = clock_timestamp(),
               updated_at = clock_timestamp()
          FROM ended e WHERE s.name = e.job;
        -- 3. Claim due jobs. Bounded catch-up: one run, the missed intervals counted.
        FOR j IN
            SELECT s.* FROM public.scheduled_jobs s
             WHERE s.enabled AND s.next_run_at <= clock_timestamp()
               AND NOT EXISTS (SELECT 1 FROM public.scheduled_job_runs r
                                WHERE r.job = s.name
                                  AND r.status IN ('claimed', 'published', 'running'))
             ORDER BY s.next_run_at
             FOR UPDATE OF s SKIP LOCKED
        LOOP
            skipped := floor(extract(epoch FROM clock_timestamp() - j.next_run_at)
                             / j.interval_seconds)::integer;
            rid := gen_random_uuid();
            INSERT INTO public.scheduled_job_runs
                   (id, job, scheduled_for, status, claimed_by, lease_until, catch_up)
            VALUES (rid, j.name, j.next_run_at, 'claimed', p_owner,
                    clock_timestamp() + make_interval(secs => lease), skipped);
            UPDATE public.scheduled_jobs s
               SET next_run_at = j.next_run_at
                                 + make_interval(secs => j.interval_seconds * (skipped + 1)),
                   missed_runs = s.missed_runs + skipped, updated_at = clock_timestamp()
             WHERE s.name = j.name;
            run_id := rid; job := j.name; task := j.task; catch_up := skipped;
            RETURN NEXT;
        END LOOP;
        -- 4. Finished runs are kept 30 days.
        DELETE FROM public.scheduled_job_runs
         WHERE id IN (SELECT r.id FROM public.scheduled_job_runs r
                       WHERE r.finished_at < clock_timestamp() - interval '30 days'
                       LIMIT 1000);
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    f"""
    CREATE FUNCTION public.nexus_schedule_mark(p_run uuid, p_status text, p_error text)
    RETURNS boolean
    {_DEFINER} AS $fn$
    DECLARE
        r record;
    BEGIN
        PERFORM public.nexus_dispatch_require_platform();
        IF p_status = 'published' THEN
            UPDATE public.scheduled_job_runs SET status = 'published',
                   published_at = clock_timestamp()
             WHERE id = p_run AND status = 'claimed';
            RETURN FOUND;
        ELSIF p_status = 'running' THEN
            -- Only a run still within its dispatch lease may start: a lost run's late message,
            -- or a second delivery of a started one, gets false and must do nothing.
            UPDATE public.scheduled_job_runs u SET status = 'running',
                   started_at = clock_timestamp(),
                   lease_until = clock_timestamp()
                                 + make_interval(secs => s.max_runtime_seconds)
              FROM public.scheduled_jobs s
             WHERE u.id = p_run AND s.name = u.job
               AND u.status IN ('claimed', 'published') AND u.lease_until >= clock_timestamp();
            RETURN FOUND;
        ELSIF p_status IN ('succeeded', 'failed') THEN
            UPDATE public.scheduled_job_runs SET status = p_status,
                   finished_at = clock_timestamp(),
                   error = CASE WHEN p_status = 'failed' THEN left(p_error, 64) END
             WHERE id = p_run AND status = 'running'
            RETURNING id, job INTO r;
            IF r.id IS NULL THEN
                RETURN false;
            END IF;
            UPDATE public.scheduled_jobs SET last_run_id = r.id, last_status = p_status,
                   last_finished_at = clock_timestamp(), updated_at = clock_timestamp()
             WHERE name = r.job;
            RETURN true;
        END IF;
        RAISE EXCEPTION 'invalid run status' USING ERRCODE = 'invalid_parameter_value';
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
    f"""
    CREATE FUNCTION public.nexus_schedule_status()
    RETURNS TABLE (name text, task text, enabled boolean, interval_seconds integer,
                   next_run_at timestamptz, missed_runs bigint, last_status text,
                   last_finished_at timestamptz, active_status text,
                   active_since timestamptz, succeeded_24h bigint, failed_24h bigint,
                   lost_24h bigint)
    {_DEFINER} AS $fn$
    #variable_conflict use_column
    BEGIN
        PERFORM public.nexus_dispatch_require_platform();
        RETURN QUERY
        SELECT s.name, s.task, s.enabled, s.interval_seconds, s.next_run_at, s.missed_runs,
               s.last_status, s.last_finished_at, a.status, a.claimed_at,
               count(*) FILTER (WHERE h.status = 'succeeded'),
               count(*) FILTER (WHERE h.status = 'failed'),
               count(*) FILTER (WHERE h.status IN ('lost', 'abandoned'))
          FROM public.scheduled_jobs s
          LEFT JOIN public.scheduled_job_runs a
                 ON a.job = s.name AND a.status IN ('claimed', 'published', 'running')
          LEFT JOIN public.scheduled_job_runs h
                 ON h.job = s.name AND h.finished_at > clock_timestamp() - interval '24 hours'
         GROUP BY s.name, a.status, a.claimed_at
         ORDER BY s.name;
    END
    $fn$
    """,  # noqa: S608 - fixed SQL fragments only, no external input
]

_DEFINER_SIGNATURES = (
    "nexus_recovery_scan(integer, integer, integer, integer, integer, integer, integer)",
    "nexus_recovery_resolve()",
    "nexus_schedule_claim(jsonb, text, integer)",
    "nexus_schedule_mark(uuid, text, text)",
    "nexus_schedule_status()",
)

_POLICIES = [
    # The runtime role: its own workspace's recovery rows (insert/update; never delete).
    "CREATE POLICY task_recovery_app_tenant ON public.task_recovery FOR ALL TO nexus_app "
    "USING (tenant_id = public.nexus_ctx_tenant()) "
    "WITH CHECK (tenant_id = public.nexus_ctx_tenant())",
    # The definer role: every workspace, only inside the platform-only functions above.
    f"CREATE POLICY task_recovery_dispatch ON public.task_recovery FOR ALL TO {_D} "
    "USING (true) WITH CHECK (true)",
    f"CREATE POLICY scheduled_jobs_dispatch ON public.scheduled_jobs FOR ALL TO {_D} "
    "USING (true) WITH CHECK (true)",
    f"CREATE POLICY scheduled_job_runs_dispatch ON public.scheduled_job_runs FOR ALL TO {_D} "
    "USING (true) WITH CHECK (true)",
    # Operators (migration credentials) may read the schedule and the recovery record.
    "CREATE POLICY task_recovery_operator ON public.task_recovery FOR SELECT TO nexus_owner "
    "USING (true)",
    "CREATE POLICY scheduled_jobs_operator ON public.scheduled_jobs FOR SELECT TO nexus_owner "
    "USING (true)",
    "CREATE POLICY scheduled_job_runs_operator ON public.scheduled_job_runs FOR SELECT "
    "TO nexus_owner USING (true)",
    # The scan reads these across workspaces (only the columns granted below).
    f"CREATE POLICY tenants_dispatch ON public.tenants FOR SELECT TO {_D} USING (true)",
    f"CREATE POLICY agent_runs_dispatch ON public.agent_runs FOR SELECT TO {_D} USING (true)",
    f"CREATE POLICY eval_runs_dispatch ON public.eval_runs FOR SELECT TO {_D} USING (true)",
    f"CREATE POLICY eval_results_dispatch ON public.eval_results FOR SELECT TO {_D} USING (true)",
    f"CREATE POLICY document_ingestions_dispatch ON public.document_ingestions FOR SELECT "
    f"TO {_D} USING (true)",
]

_GRANTS = [
    # Default privileges gave nexus_app full DML on the new tables: replace them.
    "REVOKE ALL ON public.task_recovery, public.scheduled_jobs, public.scheduled_job_runs "
    "FROM nexus_app",
    "GRANT SELECT, INSERT (tenant_id, kind, target_id, fingerprint, next_attempt_at) "
    "ON public.task_recovery TO nexus_app",
    "GRANT UPDATE (fingerprint, attempts, total_attempts, deferrals, last_attempt_at, "
    "next_attempt_at, last_outcome, terminal_at, resolved_at, updated_at) "
    "ON public.task_recovery TO nexus_app",
    f"GRANT SELECT, UPDATE (resolved_at, last_outcome, updated_at), DELETE "
    f"ON public.task_recovery TO {_D}",
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.scheduled_job_runs TO {_D}",
    f"GRANT SELECT, INSERT, UPDATE ON public.scheduled_jobs TO {_D}",
    "GRANT SELECT ON public.task_recovery, public.scheduled_jobs, public.scheduled_job_runs "
    "TO nexus_owner",
    f"GRANT SELECT (id, status) ON public.tenants TO {_D}",
    f"GRANT SELECT (id, tenant_id, status, created_at, heartbeat_at, step_count) "
    f"ON public.agent_runs TO {_D}",
    f"GRANT SELECT (id, tenant_id, status, created_at, started_at) ON public.eval_runs TO {_D}",
    f"GRANT SELECT (tenant_id, run_id, created_at) ON public.eval_results TO {_D}",
    f"GRANT SELECT (tenant_id, document_id, status, attempts, updated_at) "
    f"ON public.document_ingestions TO {_D}",
]


def upgrade() -> None:
    op.execute(_PRECHECK)
    for ddl in _TABLES:
        op.execute(ddl)
    for table in _NEW_TABLES:
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
    op.execute(_STATE)
    op.execute(_REQUIRE_PLATFORM)
    for ddl in _DEFINERS:
        op.execute(ddl)
    # Re-own the definer functions (needs SET ROLE on the new owner and, for these statements
    # only, CREATE on the schema for it), then set their ACL as the owner.
    op.execute(f"GRANT CREATE ON SCHEMA public TO {_D}")
    for signature in _DEFINER_SIGNATURES:
        op.execute(f"ALTER FUNCTION public.{signature} OWNER TO {_D}")
    op.execute(f"REVOKE CREATE ON SCHEMA public FROM {_D}")
    op.execute(f"SET ROLE {_D}")
    for signature in _DEFINER_SIGNATURES:
        op.execute(
            f"REVOKE ALL ON FUNCTION public.{signature} "
            "FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger, nexus_owner"
        )
        op.execute(f"GRANT EXECUTE ON FUNCTION public.{signature} TO nexus_app")
    op.execute("RESET ROLE")
    # The helpers run inside the definers (as nexus_dispatch) and, for the state, as nexus_app.
    for helper in ("nexus_recovery_state(uuid, text, uuid)", "nexus_dispatch_require_platform()"):
        op.execute(f"REVOKE ALL ON FUNCTION public.{helper} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION public.{helper} TO nexus_app, {_D}")
    for ddl in _POLICIES:
        op.execute(ddl)
    for ddl in _GRANTS:
        op.execute(ddl)


def downgrade() -> None:
    # Only what 0029 added. Recovery and schedule history is operational state, not user data.
    op.execute(f"SET ROLE {_D}")  # only the owner may drop (membership is SET, not INHERIT)
    for signature in reversed(_DEFINER_SIGNATURES):
        op.execute(f"DROP FUNCTION public.{signature}")
    op.execute("RESET ROLE")
    op.execute("DROP FUNCTION public.nexus_dispatch_require_platform()")
    op.execute("DROP FUNCTION public.nexus_recovery_state(uuid, text, uuid)")
    for table, policy in (
        ("tenants", "tenants_dispatch"), ("agent_runs", "agent_runs_dispatch"),
        ("eval_runs", "eval_runs_dispatch"), ("eval_results", "eval_results_dispatch"),
        ("document_ingestions", "document_ingestions_dispatch"),
    ):  # fmt: skip
        op.execute(f"DROP POLICY {policy} ON public.{table}")
    op.execute(f"REVOKE ALL ON public.tenants, public.agent_runs, public.eval_runs, "
               f"public.eval_results, public.document_ingestions FROM {_D}")  # fmt: skip
    for index in ("ix_agent_runs_unsettled", "ix_eval_runs_unsettled",
                  "ix_document_ingestions_unsettled"):  # fmt: skip
        op.execute(f"DROP INDEX public.{index}")
    op.execute("DROP TABLE public.scheduled_job_runs")
    op.execute("DROP TABLE public.scheduled_jobs")
    op.execute("DROP TABLE public.task_recovery")
