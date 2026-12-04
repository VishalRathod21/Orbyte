-- =============================================================================================
-- Nexus AI — idempotent database bootstrap.
--
-- Run as a SUPERUSER against the target database (e.g. `nexus`). Safe to re-run.
-- Used by: docker-entrypoint-initdb.d (compose), integration tests, and (later) a K8s Job.
--
-- Required session settings (passed via PGOPTIONS or connection server_settings, never inline):
--   nexus.owner_password   password for nexus_owner (schema owner, runs migrations)
--   nexus.app_password     password for nexus_app   (runtime role, least privilege)
-- Optional (M2):
--   nexus.recon_password   password for nexus_recon (reconciler), at least 16 characters. The role
--                          is always LOGIN; if this is unset, no password is assigned (a new role
--                          has none and cannot authenticate; an existing one keeps its password).
--                          Provision it explicitly before enabling the reconciler service.
--   nexus.purge_password   (Milestone 4.1) password for nexus_purge, at least 16 characters. Same
--                          rules as nexus.recon_password: optional, never invented.
--
-- Roles:
--   nexus_owner   owns the schema and all tables; used ONLY by `nexus migrate`.
--   nexus_app     used by api/worker/beat. DML only. Not owner, not superuser, NOBYPASSRLS,
--                 so Row-Level Security policies (M1) are enforced against it.
--   nexus_recon   (M2) the budget reconciler's login role. Same attribute limits as nexus_app.
--   nexus_ledger  (M2) NOLOGIN. Owns the gateway's SECURITY DEFINER functions, the only code that
--                 writes budget counters. Only nexus_owner may SET ROLE to it (never INHERIT).
--   nexus_retention (Milestone 4.1) NOLOGIN. Owns the retention purge functions (SECURITY DEFINER),
--                 the only code that may delete or redact retained records. Only nexus_owner may
--                 SET ROLE to it (never INHERIT).
--   nexus_purge   (Milestone 4.1) the retention worker's and CLI's login role. Holds no table
--                 privileges at all, only EXECUTE on the named purge functions (migration 0028).
--   nexus_dispatch (Milestone 5) NOLOGIN. Owns the task-recovery scan and the durable schedule's
--                 SECURITY DEFINER functions (migration 0029). Only nexus_owner may SET ROLE to it
--                 (never INHERIT).
--
-- Migration 0011 requires the M2 roles: re-run this script before upgrading past 0010.
-- Migration 0028 requires nexus_retention and nexus_purge: re-run it before upgrading past 0027.
-- Migration 0029 requires nexus_dispatch: re-run it before upgrading past 0028.
-- =============================================================================================

-- pgvector is not a trusted extension, so the superuser creates it here (migrations run as
-- nexus_owner and only verify it exists).
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS citext;

DO $bootstrap$
DECLARE
    owner_pw text := current_setting('nexus.owner_password', true);
    app_pw   text := current_setting('nexus.app_password', true);
    recon_pw text := current_setting('nexus.recon_password', true);
    purge_pw text := current_setting('nexus.purge_password', true);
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

    -- M2 (ADR-0020, D2): the reconciler login role and the ledger definer role. nexus_recon is
    -- always LOGIN. The script never invents a password: without nexus.recon_password a new role
    -- has none (password authentication fails) and an existing role's password is left untouched.
    IF coalesce(recon_pw, '') <> '' AND length(btrim(recon_pw)) < 16 THEN
        RAISE EXCEPTION 'nexus.recon_password must be at least 16 characters';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_recon') THEN
        CREATE ROLE nexus_recon LOGIN;
    END IF;
    IF coalesce(recon_pw, '') <> '' THEN
        EXECUTE format('ALTER ROLE nexus_recon PASSWORD %L', recon_pw);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_ledger') THEN
        CREATE ROLE nexus_ledger NOLOGIN;
    END IF;

    -- Milestone 4.1: the retention definer role and the purge login role. Like nexus_recon, the
    -- script never invents a password for nexus_purge.
    IF coalesce(purge_pw, '') <> '' AND length(btrim(purge_pw)) < 16 THEN
        RAISE EXCEPTION 'nexus.purge_password must be at least 16 characters';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_retention') THEN
        CREATE ROLE nexus_retention NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_purge') THEN
        CREATE ROLE nexus_purge LOGIN;
    END IF;
    IF coalesce(purge_pw, '') <> '' THEN
        EXECUTE format('ALTER ROLE nexus_purge PASSWORD %L', purge_pw);
    END IF;

    -- Milestone 5: the task-recovery and schedule definer role (never logs in).
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_dispatch') THEN
        CREATE ROLE nexus_dispatch NOLOGIN;
    END IF;

    -- Explicitly (re)assert least-privilege attributes on every run.
    ALTER ROLE nexus_owner  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    ALTER ROLE nexus_app    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
    ALTER ROLE nexus_recon  LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
                            NOINHERIT;
    ALTER ROLE nexus_ledger NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
                            NOINHERIT;
    ALTER ROLE nexus_retention NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION
                               NOBYPASSRLS NOINHERIT;
    ALTER ROLE nexus_purge  LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
                            NOINHERIT;
    ALTER ROLE nexus_dispatch NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION
                              NOBYPASSRLS NOINHERIT;

    EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database());
    EXECUTE format('GRANT CONNECT, TEMPORARY ON DATABASE %I TO nexus_owner', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO nexus_app', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO nexus_recon', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO nexus_purge', current_database());
END
$bootstrap$;

-- nexus_owner may SET ROLE nexus_ledger (to assign and drop definer functions in migrations) but
-- never inherits its privileges. Nobody else is a member of nexus_ledger or nexus_recon.
GRANT nexus_ledger TO nexus_owner WITH INHERIT FALSE, SET TRUE;
-- Milestone 4.1: the same arrangement for the retention definer role. Nobody is a member of
-- nexus_purge, and nexus_purge is a member of nothing.
GRANT nexus_retention TO nexus_owner WITH INHERIT FALSE, SET TRUE;
-- Milestone 5: the same arrangement for the task-recovery and schedule definer role.
GRANT nexus_dispatch TO nexus_owner WITH INHERIT FALSE, SET TRUE;

-- Schema: owned by nexus_owner; nobody else may create objects in it.
ALTER SCHEMA public OWNER TO nexus_owner;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO nexus_app;
GRANT USAGE ON SCHEMA public TO nexus_recon, nexus_ledger;
GRANT USAGE ON SCHEMA public TO nexus_retention, nexus_purge;
GRANT USAGE ON SCHEMA public TO nexus_dispatch;

-- Objects created by nexus_owner (i.e. by migrations) are automatically usable by nexus_app.
-- Tables that need stricter rules (e.g. append-only audit_log) REVOKE in their own migration.
ALTER DEFAULT PRIVILEGES FOR ROLE nexus_owner IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO nexus_app;
ALTER DEFAULT PRIVILEGES FOR ROLE nexus_owner IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO nexus_app;
ALTER DEFAULT PRIVILEGES FOR ROLE nexus_owner IN SCHEMA public
    GRANT EXECUTE ON FUNCTIONS TO nexus_app;

-- NOTE: this script deliberately does NOT grant privileges on *existing* tables or sequences.
-- Migrations own per-table grants (e.g. 0003 replaces the default table-wide DML with column-level
-- grants and no DELETE). A blanket "GRANT ... ON ALL TABLES" here would silently undo that
-- least-privilege model whenever the bootstrap is re-run (security fix, approved 2026-11-21).

-- Guard rails: runtime queries can't hang forever; migrations fail fast instead of queueing
-- behind long-running locks.
ALTER ROLE nexus_app   SET statement_timeout = '30s';
ALTER ROLE nexus_app   SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE nexus_recon SET statement_timeout = '30s';
ALTER ROLE nexus_recon SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE nexus_owner SET lock_timeout = '10s';
-- Milestone 4.1: one document purge holds its transaction across the object-storage and Qdrant
-- deletes (so a legal hold can't land in between); each is bounded well below these limits.
ALTER ROLE nexus_purge SET statement_timeout = '60s';
ALTER ROLE nexus_purge SET idle_in_transaction_session_timeout = '120s';
ALTER ROLE nexus_purge SET lock_timeout = '10s';
