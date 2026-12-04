"""Agents: definitions, runs with a database-enforced lifecycle, append-only run events (Phase 5).

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-28

Migrations 0001-0022 are untouched. Design: ADR-0044.

**agents.** A workspace's agent definitions: a template (``rag_qa`` or ``tool_loop``), a model
alias, an allow-list of tools and execution limits, all in ``config`` (validated by the
application; bounded here). ``version`` increases on every change; a run records the version it
ran. No deletion: an agent is disabled.

**agent_runs.** One execution. The status follows a fixed state machine enforced by a trigger:

    queued -> running | cancelled
    running -> running (heartbeat, step, checkpoint) | succeeded | failed | timed_out | cancelled
              | awaiting_approval
    awaiting_approval -> running | cancelled | timed_out | failed

Terminal states (succeeded, failed, timed_out, cancelled) never change again, and the identity,
input, agent and creator of a run never change. ``cancel_requested`` can only be set (never
cleared); the worker sees it before every step. ``idempotency_key`` is unique per workspace and
agent, so a retried request cannot start a second run.

**agent_run_events.** Append-only. ``seq`` is assigned by a trigger under the run row's lock
(total, gap-free order). An event can only be added to a run of the same workspace.

Row-level security confines all three tables to the context's tenant. Who in the workspace may
see a run (its creator, or managers) is the application's rule. No role can delete or truncate.
Downgrade drops the three tables.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TENANT = "public.nexus_ctx_tenant()"

_AGENTS = """
CREATE TABLE public.agents (
    id            uuid PRIMARY KEY,
    tenant_id     uuid NOT NULL REFERENCES public.tenants (id),
    name          text NOT NULL CHECK (
        char_length(name) BETWEEN 1 AND 100 AND name = btrim(name) AND name !~ '[[:cntrl:]]'),
    description   text NOT NULL DEFAULT '' CHECK (char_length(description) <= 1000),
    template      text NOT NULL CHECK (template IN ('rag_qa', 'tool_loop')),
    config        jsonb NOT NULL CHECK (
        jsonb_typeof(config) = 'object' AND octet_length(config::text) <= 20000),
    enabled       boolean NOT NULL DEFAULT true,
    version       integer NOT NULL DEFAULT 1 CHECK (version BETWEEN 1 AND 1000000),
    created_by    uuid NOT NULL REFERENCES public.users (id),
    created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT uq_agents_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT uq_agents_tenant_name UNIQUE (tenant_id, name)
)
"""

_RUNS = """
CREATE TABLE public.agent_runs (
    id                uuid PRIMARY KEY,
    tenant_id         uuid NOT NULL,
    agent_id          uuid NOT NULL,
    agent_version     integer NOT NULL CHECK (agent_version >= 1),
    status            text NOT NULL DEFAULT 'queued' CHECK (status IN (
        'queued', 'running', 'awaiting_approval', 'succeeded', 'failed', 'timed_out',
        'cancelled')),
    input             text NOT NULL CHECK (char_length(input) BETWEEN 1 AND 8000),
    output            jsonb NULL CHECK (output IS NULL OR octet_length(output::text) <= 200000),
    error_code        text NULL CHECK (error_code ~ '^[a-z][a-z0-9_]{0,63}$'),
    step_count        integer NOT NULL DEFAULT 0 CHECK (step_count BETWEEN 0 AND 1000),
    tool_calls        integer NOT NULL DEFAULT 0 CHECK (tool_calls BETWEEN 0 AND 1000),
    checkpoint        jsonb NULL CHECK (
        checkpoint IS NULL OR octet_length(checkpoint::text) <= 500000),
    cancel_requested  boolean NOT NULL DEFAULT false,
    idempotency_key   text NULL CHECK (idempotency_key ~ '^[A-Za-z0-9._:-]{1,128}$'),
    created_by        uuid NOT NULL REFERENCES public.users (id),
    created_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    started_at        timestamptz NULL,
    heartbeat_at      timestamptz NULL,
    finished_at       timestamptz NULL,
    deadline_at       timestamptz NULL,
    CONSTRAINT uq_agent_runs_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT fk_agent_runs_agent FOREIGN KEY (tenant_id, agent_id)
        REFERENCES public.agents (tenant_id, id),
    CONSTRAINT ck_agent_runs_finished CHECK (
        (status IN ('succeeded', 'failed', 'timed_out', 'cancelled')) = (finished_at IS NOT NULL)),
    CONSTRAINT ck_agent_runs_error CHECK (
        (status IN ('failed', 'timed_out')) = (error_code IS NOT NULL))
)
"""

_EVENTS = """
CREATE TABLE public.agent_run_events (
    id          uuid PRIMARY KEY,
    tenant_id   uuid NOT NULL,
    run_id      uuid NOT NULL,
    seq         integer NOT NULL CHECK (seq BETWEEN 1 AND 100000),
    type        text NOT NULL CHECK (type ~ '^[a-z][a-z0-9_.]{0,63}$'),
    payload     jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (
        jsonb_typeof(payload) = 'object' AND octet_length(payload::text) <= 50000),
    created_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT uq_agent_run_events_seq UNIQUE (run_id, seq),
    CONSTRAINT fk_agent_run_events_run FOREIGN KEY (tenant_id, run_id)
        REFERENCES public.agent_runs (tenant_id, id)
)
"""

_INDEXES = [
    "CREATE UNIQUE INDEX uq_agent_runs_idempotency ON public.agent_runs "
    "(tenant_id, agent_id, idempotency_key) WHERE idempotency_key IS NOT NULL",
    "CREATE INDEX ix_agent_runs_agent ON public.agent_runs (tenant_id, agent_id, created_at DESC)",
    "CREATE INDEX ix_agent_runs_creator ON public.agent_runs "
    "(tenant_id, created_by, created_at DESC)",
]

_GUARD = """
CREATE FUNCTION public.nexus_agent_run_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
DECLARE
    allowed boolean;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'queued' OR NEW.started_at IS NOT NULL OR NEW.finished_at IS NOT NULL
           OR NEW.step_count <> 0 OR NEW.tool_calls <> 0 OR NEW.cancel_requested THEN
            RAISE EXCEPTION 'a run starts queued' USING ERRCODE = 'check_violation';
        END IF;
        NEW.created_at := pg_catalog.clock_timestamp();
        RETURN NEW;
    END IF;
    IF (NEW.id, NEW.tenant_id, NEW.agent_id, NEW.agent_version, NEW.input, NEW.created_by,
        NEW.created_at, NEW.idempotency_key)
       IS DISTINCT FROM
       (OLD.id, OLD.tenant_id, OLD.agent_id, OLD.agent_version, OLD.input, OLD.created_by,
        OLD.created_at, OLD.idempotency_key) THEN
        RAISE EXCEPTION 'run identity is immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status IN ('succeeded', 'failed', 'timed_out', 'cancelled') THEN
        RAISE EXCEPTION 'a finished run cannot change' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.cancel_requested AND NOT NEW.cancel_requested THEN
        RAISE EXCEPTION 'a cancel request cannot be withdrawn'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.step_count < OLD.step_count OR NEW.tool_calls < OLD.tool_calls THEN
        RAISE EXCEPTION 'run counters only increase' USING ERRCODE = 'check_violation';
    END IF;
    allowed := NEW.status = OLD.status OR (OLD.status, NEW.status) IN (
        ('queued', 'running'), ('queued', 'cancelled'),
        ('running', 'succeeded'), ('running', 'failed'), ('running', 'timed_out'),
        ('running', 'cancelled'), ('running', 'awaiting_approval'),
        ('awaiting_approval', 'running'), ('awaiting_approval', 'cancelled'),
        ('awaiting_approval', 'timed_out'), ('awaiting_approval', 'failed'));
    IF NOT allowed THEN
        RAISE EXCEPTION 'invalid run transition % -> %', OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.status = 'running' AND OLD.status = 'queued' THEN
        NEW.started_at := pg_catalog.clock_timestamp();
    END IF;
    IF NEW.status IN ('succeeded', 'failed', 'timed_out', 'cancelled') THEN
        NEW.finished_at := pg_catalog.clock_timestamp();
    END IF;
    RETURN NEW;
END
$fn$
"""

_AGENT_GUARD = """
CREATE FUNCTION public.nexus_agent_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.version := 1;
        NEW.created_at := pg_catalog.clock_timestamp();
        NEW.updated_at := NEW.created_at;
        RETURN NEW;
    END IF;
    IF (NEW.id, NEW.tenant_id, NEW.created_by, NEW.created_at, NEW.template)
       IS DISTINCT FROM (OLD.id, OLD.tenant_id, OLD.created_by, OLD.created_at, OLD.template) THEN
        RAISE EXCEPTION 'agent identity and template are immutable'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.version := OLD.version + 1;
    NEW.updated_at := pg_catalog.clock_timestamp();
    RETURN NEW;
END
$fn$
"""

_SEQ = """
CREATE FUNCTION public.nexus_agent_run_event_seq() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    PERFORM 1 FROM public.agent_runs
     WHERE tenant_id = NEW.tenant_id AND id = NEW.run_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'run not found' USING ERRCODE = 'foreign_key_violation';
    END IF;
    SELECT COALESCE(max(seq), 0) + 1 INTO NEW.seq FROM public.agent_run_events
     WHERE tenant_id = NEW.tenant_id AND run_id = NEW.run_id;
    NEW.created_at := pg_catalog.clock_timestamp();
    RETURN NEW;
END
$fn$
"""

_TRIGGERS = [
    "CREATE TRIGGER trg_agents_guard BEFORE INSERT OR UPDATE ON public.agents "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_agent_guard()",
    "CREATE TRIGGER trg_agent_runs_guard BEFORE INSERT OR UPDATE ON public.agent_runs "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_agent_run_guard()",
    "CREATE TRIGGER trg_agent_run_events_seq BEFORE INSERT ON public.agent_run_events "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_agent_run_event_seq()",
    "CREATE TRIGGER trg_agent_run_events_immutable BEFORE UPDATE OR DELETE "
    "ON public.agent_run_events FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
    *[
        f"CREATE TRIGGER trg_{t}_no_truncate BEFORE TRUNCATE ON public.{t} "
        "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_immutable_row()"
        for t in ("agents", "agent_runs", "agent_run_events")
    ],
]

_TABLES = ("agents", "agent_runs", "agent_run_events")

_GRANTS = [
    "REVOKE ALL ON public.agents, public.agent_runs, public.agent_run_events "
    "FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "REVOKE ALL ON FUNCTION public.nexus_agent_guard() FROM PUBLIC, nexus_app",
    "REVOKE ALL ON FUNCTION public.nexus_agent_run_guard() FROM PUBLIC, nexus_app",
    "REVOKE ALL ON FUNCTION public.nexus_agent_run_event_seq() FROM PUBLIC, nexus_app",
    "GRANT SELECT, INSERT (id, tenant_id, name, description, template, config, created_by) "
    "ON public.agents TO nexus_app",
    "GRANT UPDATE (name, description, config, enabled) ON public.agents TO nexus_app",
    "GRANT SELECT, INSERT (id, tenant_id, agent_id, agent_version, input, idempotency_key, "
    "created_by, deadline_at) ON public.agent_runs TO nexus_app",
    "GRANT UPDATE (status, output, error_code, step_count, tool_calls, checkpoint, "
    "cancel_requested, heartbeat_at, deadline_at) ON public.agent_runs TO nexus_app",
    "GRANT SELECT, INSERT (id, tenant_id, run_id, type, payload) "
    "ON public.agent_run_events TO nexus_app",
]


def upgrade() -> None:
    op.execute(_AGENTS)
    op.execute(_RUNS)
    op.execute(_EVENTS)
    for ddl in _INDEXES:
        op.execute(ddl)
    for table in _TABLES:
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_app_tenant ON public.{table} FOR ALL TO nexus_app "
            f"USING (tenant_id = {_TENANT}) WITH CHECK (tenant_id = {_TENANT})"
        )
    op.execute(_AGENT_GUARD)
    op.execute(_GUARD)
    op.execute(_SEQ)
    for ddl in _TRIGGERS:
        op.execute(ddl)
    for ddl in _GRANTS:
        op.execute(ddl)


def downgrade() -> None:
    op.execute("DROP TABLE public.agent_run_events")
    op.execute("DROP TABLE public.agent_runs")
    op.execute("DROP TABLE public.agents")
    op.execute("DROP FUNCTION public.nexus_agent_run_event_seq()")
    op.execute("DROP FUNCTION public.nexus_agent_run_guard()")
    op.execute("DROP FUNCTION public.nexus_agent_guard()")
