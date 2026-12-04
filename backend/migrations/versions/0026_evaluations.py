"""Evaluations: a workspace's question sets, runs against its documents, per-case results (Phase 8).

Revision ID: 0026
Revises: 0025
Create Date: 2026-11-28

Migrations 0001-0025 are untouched. Design: ADR-0047.

**eval_datasets / eval_cases.** A named set of questions, each with deterministic expectations:
documents that should be retrieved, phrases the answer must or must not contain, or that the
answer should decline. Cases are append-only (a changed case is a new dataset version).

**eval_runs.** One execution of a dataset with one model; status follows queued -> running ->
succeeded | failed | cancelled (trigger); the dataset's case count and the summary are recorded.

**eval_results.** One row per case and run, append-only, written by the evaluation task.

Row-level security confines all tables to the tenant; no role can delete or truncate. Downgrade
drops the tables.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TENANT = "public.nexus_ctx_tenant()"

_DATASETS = """
CREATE TABLE public.eval_datasets (
    id           uuid PRIMARY KEY,
    tenant_id    uuid NOT NULL REFERENCES public.tenants (id),
    name         text NOT NULL CHECK (
        char_length(name) BETWEEN 1 AND 100 AND name = btrim(name) AND name !~ '[[:cntrl:]]'),
    description  text NOT NULL DEFAULT '' CHECK (char_length(description) <= 1000),
    case_count   integer NOT NULL CHECK (case_count BETWEEN 1 AND 500),
    created_by   uuid NOT NULL REFERENCES public.users (id),
    created_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT uq_eval_datasets_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT uq_eval_datasets_tenant_name UNIQUE (tenant_id, name)
)
"""

_CASES = """
CREATE TABLE public.eval_cases (
    id                  uuid PRIMARY KEY,
    tenant_id           uuid NOT NULL,
    dataset_id          uuid NOT NULL,
    position            integer NOT NULL CHECK (position BETWEEN 1 AND 500),
    question            text NOT NULL CHECK (char_length(question) BETWEEN 1 AND 2000),
    expected_documents  uuid[] NOT NULL DEFAULT '{}' CHECK (cardinality(expected_documents) <= 10),
    must_include        text[] NOT NULL DEFAULT '{}' CHECK (cardinality(must_include) <= 10),
    must_not_include    text[] NOT NULL DEFAULT '{}' CHECK (cardinality(must_not_include) <= 10),
    expect_decline      boolean NOT NULL DEFAULT false,
    CONSTRAINT uq_eval_cases_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT uq_eval_cases_position UNIQUE (dataset_id, position),
    CONSTRAINT fk_eval_cases_dataset FOREIGN KEY (tenant_id, dataset_id)
        REFERENCES public.eval_datasets (tenant_id, id)
)
"""

_RUNS = """
CREATE TABLE public.eval_runs (
    id            uuid PRIMARY KEY,
    tenant_id     uuid NOT NULL,
    dataset_id    uuid NOT NULL,
    model_alias   text NOT NULL CHECK (model_alias ~ '^[a-z][a-z0-9-]{0,63}$'),
    status        text NOT NULL DEFAULT 'queued' CHECK (status IN (
        'queued', 'running', 'succeeded', 'failed', 'cancelled')),
    summary       jsonb NULL CHECK (summary IS NULL OR (jsonb_typeof(summary) = 'object'
                                                        AND octet_length(summary::text) <= 20000)),
    error_code    text NULL CHECK (error_code ~ '^[a-z][a-z0-9_]{0,63}$'),
    created_by    uuid NOT NULL REFERENCES public.users (id),
    created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    started_at    timestamptz NULL,
    finished_at   timestamptz NULL,
    CONSTRAINT uq_eval_runs_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT fk_eval_runs_dataset FOREIGN KEY (tenant_id, dataset_id)
        REFERENCES public.eval_datasets (tenant_id, id),
    CONSTRAINT ck_eval_runs_finished CHECK (
        (status IN ('succeeded', 'failed', 'cancelled')) = (finished_at IS NOT NULL)),
    CONSTRAINT ck_eval_runs_error CHECK ((status = 'failed') = (error_code IS NOT NULL))
)
"""

_RESULTS = """
CREATE TABLE public.eval_results (
    id               uuid PRIMARY KEY,
    tenant_id        uuid NOT NULL,
    run_id           uuid NOT NULL,
    case_id          uuid NOT NULL,
    answer_status    text NOT NULL CHECK (answer_status ~ '^[a-z_]{1,40}$'),
    answer           text NULL CHECK (answer IS NULL OR char_length(answer) <= 4000),
    retrieved_documents uuid[] NOT NULL DEFAULT '{}' CHECK (cardinality(retrieved_documents) <= 20),
    retrieval_hit    boolean NULL,
    passed           boolean NOT NULL,
    failures         text[] NOT NULL DEFAULT '{}' CHECK (cardinality(failures) <= 20),
    latency_ms       integer NOT NULL CHECK (latency_ms BETWEEN 0 AND 3600000),
    created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT uq_eval_results_case UNIQUE (run_id, case_id),
    CONSTRAINT fk_eval_results_run FOREIGN KEY (tenant_id, run_id)
        REFERENCES public.eval_runs (tenant_id, id),
    CONSTRAINT fk_eval_results_case FOREIGN KEY (tenant_id, case_id)
        REFERENCES public.eval_cases (tenant_id, id)
)
"""

_RUN_GUARD = """
CREATE FUNCTION public.nexus_eval_run_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'queued' OR NEW.summary IS NOT NULL OR NEW.started_at IS NOT NULL THEN
            RAISE EXCEPTION 'an evaluation run starts queued' USING ERRCODE = 'check_violation';
        END IF;
        NEW.created_at := pg_catalog.clock_timestamp();
        RETURN NEW;
    END IF;
    IF (NEW.id, NEW.tenant_id, NEW.dataset_id, NEW.model_alias, NEW.created_by, NEW.created_at)
       IS DISTINCT FROM
       (OLD.id, OLD.tenant_id, OLD.dataset_id, OLD.model_alias, OLD.created_by, OLD.created_at)
    THEN
        RAISE EXCEPTION 'evaluation run identity is immutable'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status IN ('succeeded', 'failed', 'cancelled') THEN
        RAISE EXCEPTION 'a finished evaluation run cannot change'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT (NEW.status = OLD.status OR (OLD.status, NEW.status) IN (
        ('queued', 'running'), ('queued', 'cancelled'), ('running', 'succeeded'),
        ('running', 'failed'), ('running', 'cancelled'))) THEN
        RAISE EXCEPTION 'invalid evaluation run transition % -> %', OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.status = 'running' AND OLD.status = 'queued' THEN
        NEW.started_at := pg_catalog.clock_timestamp();
    END IF;
    IF NEW.status IN ('succeeded', 'failed', 'cancelled') THEN
        NEW.finished_at := pg_catalog.clock_timestamp();
    END IF;
    RETURN NEW;
END
$fn$
"""

_TABLES = ("eval_datasets", "eval_cases", "eval_runs", "eval_results")
_IMMUTABLE = ("eval_datasets", "eval_cases", "eval_results")

_GRANTS = [
    "REVOKE ALL ON public.eval_datasets, public.eval_cases, public.eval_runs, public.eval_results "
    "FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "REVOKE ALL ON FUNCTION public.nexus_eval_run_guard() FROM PUBLIC, nexus_app",
    "GRANT SELECT, INSERT (id, tenant_id, name, description, case_count, created_by) "
    "ON public.eval_datasets TO nexus_app",
    "GRANT SELECT, INSERT (id, tenant_id, dataset_id, position, question, expected_documents, "
    "must_include, must_not_include, expect_decline) ON public.eval_cases TO nexus_app",
    "GRANT SELECT, INSERT (id, tenant_id, dataset_id, model_alias, created_by) "
    "ON public.eval_runs TO nexus_app",
    "GRANT UPDATE (status, summary, error_code) ON public.eval_runs TO nexus_app",
    "GRANT SELECT, INSERT (id, tenant_id, run_id, case_id, answer_status, answer, "
    "retrieved_documents, retrieval_hit, passed, failures, latency_ms) "
    "ON public.eval_results TO nexus_app",
]


def upgrade() -> None:
    for ddl in (_DATASETS, _CASES, _RUNS, _RESULTS):
        op.execute(ddl)
    op.execute(
        "CREATE INDEX ix_eval_runs_dataset ON public.eval_runs (tenant_id, dataset_id, created_at DESC)"
    )
    for table in _TABLES:
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_app_tenant ON public.{table} FOR ALL TO nexus_app "
            f"USING (tenant_id = {_TENANT}) WITH CHECK (tenant_id = {_TENANT})"
        )
        op.execute(
            f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON public.{table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_immutable_row()"
        )
    for table in _IMMUTABLE:
        op.execute(
            f"CREATE TRIGGER trg_{table}_immutable BEFORE UPDATE OR DELETE ON public.{table} "
            "FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()"
        )
    op.execute(_RUN_GUARD)
    op.execute(
        "CREATE TRIGGER trg_eval_runs_guard BEFORE INSERT OR UPDATE ON public.eval_runs "
        "FOR EACH ROW EXECUTE FUNCTION public.nexus_eval_run_guard()"
    )
    for ddl in _GRANTS:
        op.execute(ddl)


def downgrade() -> None:
    for table in ("eval_results", "eval_runs", "eval_cases", "eval_datasets"):
        op.execute(f"DROP TABLE public.{table}")
    op.execute("DROP FUNCTION public.nexus_eval_run_guard()")
