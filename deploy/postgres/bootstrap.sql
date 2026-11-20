-- =============================================================================================
-- Nexus AI — idempotent database bootstrap.
--
-- Run as a SUPERUSER against the target database (e.g. `nexus`). Safe to re-run.
-- Used by: docker-entrypoint-initdb.d (compose), integration tests, and (later) a K8s Job.
--
-- Required session settings (passed via PGOPTIONS or connection server_settings, never inline):
--   nexus.owner_password   password for nexus_owner (schema owner, runs migrations)
--   nexus.app_password     password for nexus_app   (runtime role, least privilege)
--
-- Roles:
--   nexus_owner  owns the schema and all tables; used ONLY by `nexus migrate`.
--   nexus_app    used by api/worker/beat. DML only. Not owner, not superuser, NOBYPASSRLS,
--                so Row-Level Security policies (M1) are enforced against it.
-- =============================================================================================

-- pgvector is not a trusted extension, so the superuser creates it here (migrations run as
-- nexus_owner and only verify it exists).
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS citext;

DO $bootstrap$
DECLARE
    owner_pw text := current_setting('nexus.owner_password', true);
    app_pw   text := current_setting('nexus.app_password', true);
BEGIN
    IF coalesce(owner_pw, '') = '' OR coalesce(app_pw, '') = '' THEN
        RAISE EXCEPTION 'nexus.owner_password and nexus.app_password must be set';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_owner') THEN
        EXECUTE format('CREATE ROLE nexus_owner LOGIN PASSWORD %L', owner_pw);
    ELSE
        EXECUTE format('ALTER ROLE nexus_owner LOGIN PASSWORD %L', owner_pw);
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_app') THEN
        EXECUTE format('CREATE ROLE nexus_app LOGIN PASSWORD %L', app_pw);
    ELSE
        EXECUTE format('ALTER ROLE nexus_app LOGIN PASSWORD %L', app_pw);
    END IF;

    -- Explicitly (re)assert least-privilege attributes on every run.
    ALTER ROLE nexus_owner NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    ALTER ROLE nexus_app   NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;

    EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database());
    EXECUTE format('GRANT CONNECT, TEMPORARY ON DATABASE %I TO nexus_owner', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO nexus_app', current_database());
END
$bootstrap$;

-- Schema: owned by nexus_owner; nobody else may create objects in it.
ALTER SCHEMA public OWNER TO nexus_owner;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO nexus_app;

-- Objects created by nexus_owner (i.e. by migrations) are automatically usable by nexus_app.
-- Tables that need stricter rules (e.g. append-only audit_log) REVOKE in their own migration.
ALTER DEFAULT PRIVILEGES FOR ROLE nexus_owner IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO nexus_app;
ALTER DEFAULT PRIVILEGES FOR ROLE nexus_owner IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO nexus_app;
ALTER DEFAULT PRIVILEGES FOR ROLE nexus_owner IN SCHEMA public
    GRANT EXECUTE ON FUNCTIONS TO nexus_app;

-- Re-run safety: cover objects that already exist.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO nexus_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO nexus_app;

-- Guard rails: runtime queries can't hang forever; migrations fail fast instead of queueing
-- behind long-running locks.
ALTER ROLE nexus_app   SET statement_timeout = '30s';
ALTER ROLE nexus_app   SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE nexus_owner SET lock_timeout = '10s';
