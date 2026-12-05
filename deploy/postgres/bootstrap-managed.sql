-- =============================================================================================
-- Orbyte bootstrap for a MANAGED PostgreSQL 16+ database that offers no superuser.
--
-- Use deploy/postgres/bootstrap.sql wherever a superuser exists. This variant is for providers
-- whose account role has CREATEROLE but is not a superuser. Read deploy/cloud-demo/README.md
-- first: such a database cannot run the migrations itself, and the result deviates from the
-- standard installation in one stated way (see "Deviation" below).
--
-- Run it as the provider's account role, connected to the application database, BEFORE the
-- schema is transferred with deploy/cloud-demo/transfer_schema.py:
--
--   PGOPTIONS="-c nexus.owner_password=... -c nexus.app_password=..." \
--     psql "$PROVIDER_ADMIN_URL" -v ON_ERROR_STOP=1 -f deploy/postgres/bootstrap-managed.sql
--
-- Afterwards run deploy/postgres/bootstrap-managed-finish.sql, which removes the temporary
-- grants made here and verifies the result.
--
-- What it creates is the same as bootstrap.sql: nexus_owner, nexus_app, nexus_recon,
-- nexus_purge (LOGIN) and nexus_ledger, nexus_retention, nexus_dispatch (NOLOGIN), with the
-- same memberships, schema grants and default privileges.
--
-- Differences from bootstrap.sql, and why:
--   * Role attributes are VERIFIED, not asserted: only a superuser may write NOSUPERUSER, and
--     a role created without attributes has none.
--   * The account role grants itself SET on nexus_owner and the three definer roles, and
--     nexus_owner CREATE on the database. Both are needed only to hand over the schema and to
--     restore objects under their owners; bootstrap-managed-finish.sql revokes them.
--
-- Deviation (cannot be avoided without a superuser): PostgreSQL 16 gives the role that creates
-- a role an ADMIN membership in it, granted by the bootstrap superuser, and the creator cannot
-- revoke it. The account role therefore keeps ADMIN on every nexus_* role. Migration 0029
-- refuses to run in that state, which is why the migrations are run elsewhere. The account
-- role's credentials must never be given to the application.
-- =============================================================================================

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS citext;

DO $bootstrap$
DECLARE
    owner_pw text := current_setting('nexus.owner_password', true);
    app_pw   text := current_setting('nexus.app_password', true);
    recon_pw text := current_setting('nexus.recon_password', true);
    purge_pw text := current_setting('nexus.purge_password', true);
    bad      text;
BEGIN
    IF (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
        RAISE EXCEPTION 'this is a superuser session: use deploy/postgres/bootstrap.sql instead';
    END IF;
    IF coalesce(owner_pw, '') = '' OR coalesce(app_pw, '') = '' THEN
        RAISE EXCEPTION 'nexus.owner_password and nexus.app_password must be set';
    END IF;
    IF length(btrim(owner_pw)) < 16 OR length(btrim(app_pw)) < 16 THEN
        RAISE EXCEPTION 'the database is reachable from the internet: passwords need 16+ characters';
    END IF;
    IF coalesce(recon_pw, '') <> '' AND length(btrim(recon_pw)) < 16 THEN
        RAISE EXCEPTION 'nexus.recon_password must be at least 16 characters';
    END IF;
    IF coalesce(purge_pw, '') <> '' AND length(btrim(purge_pw)) < 16 THEN
        RAISE EXCEPTION 'nexus.purge_password must be at least 16 characters';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_owner') THEN
        EXECUTE format('CREATE ROLE nexus_owner LOGIN PASSWORD %L', owner_pw);
    ELSE
        EXECUTE format('ALTER ROLE nexus_owner LOGIN PASSWORD %L', owner_pw);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_app') THEN
        EXECUTE format('CREATE ROLE nexus_app LOGIN NOINHERIT PASSWORD %L', app_pw);
    ELSE
        EXECUTE format('ALTER ROLE nexus_app LOGIN NOINHERIT PASSWORD %L', app_pw);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_recon') THEN
        CREATE ROLE nexus_recon LOGIN NOINHERIT;
    END IF;
    IF coalesce(recon_pw, '') <> '' THEN
        EXECUTE format('ALTER ROLE nexus_recon PASSWORD %L', recon_pw);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_ledger') THEN
        CREATE ROLE nexus_ledger NOLOGIN NOINHERIT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_retention') THEN
        CREATE ROLE nexus_retention NOLOGIN NOINHERIT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_purge') THEN
        CREATE ROLE nexus_purge LOGIN NOINHERIT;
    END IF;
    IF coalesce(purge_pw, '') <> '' THEN
        EXECUTE format('ALTER ROLE nexus_purge PASSWORD %L', purge_pw);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_dispatch') THEN
        CREATE ROLE nexus_dispatch NOLOGIN NOINHERIT;
    END IF;

    -- The attributes bootstrap.sql asserts are verified here instead.
    SELECT string_agg(rolname, ', ') INTO bad FROM pg_roles
     WHERE rolname IN ('nexus_owner', 'nexus_app', 'nexus_recon', 'nexus_ledger',
                       'nexus_retention', 'nexus_purge', 'nexus_dispatch')
       AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls);
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'these roles have elevated attributes and must not: %', bad;
    END IF;
    SELECT string_agg(rolname, ', ') INTO bad FROM pg_roles
     WHERE (rolname IN ('nexus_ledger', 'nexus_retention', 'nexus_dispatch') AND rolcanlogin)
        OR (rolname IN ('nexus_app', 'nexus_recon', 'nexus_ledger', 'nexus_retention',
                        'nexus_purge', 'nexus_dispatch') AND rolinherit);
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'these roles have the wrong LOGIN or INHERIT attribute: %', bad;
    END IF;

    EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database());
    EXECUTE format('GRANT CONNECT, TEMPORARY ON DATABASE %I TO nexus_owner', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO nexus_app', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO nexus_recon', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO nexus_purge', current_database());

    -- TEMPORARY (revoked by bootstrap-managed-finish.sql): the account role may act as the
    -- owner and the definer roles to hand over the schema and restore objects under them, and
    -- nexus_owner may be given a schema (ALTER SCHEMA ... OWNER requires CREATE on the database).
    EXECUTE format('GRANT nexus_owner, nexus_ledger, nexus_retention, nexus_dispatch TO %I '
                   'WITH INHERIT FALSE, SET TRUE', current_user);
    EXECUTE format('GRANT CREATE ON DATABASE %I TO nexus_owner', current_database());
END
$bootstrap$;

-- nexus_owner may SET ROLE to the definer roles but never inherits their privileges.
GRANT nexus_ledger TO nexus_owner WITH INHERIT FALSE, SET TRUE;
GRANT nexus_retention TO nexus_owner WITH INHERIT FALSE, SET TRUE;
GRANT nexus_dispatch TO nexus_owner WITH INHERIT FALSE, SET TRUE;

-- Schema: owned by nexus_owner; nobody else may create objects in it.
ALTER SCHEMA public OWNER TO nexus_owner;
SET ROLE nexus_owner;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO nexus_app;
GRANT USAGE ON SCHEMA public TO nexus_recon, nexus_ledger;
GRANT USAGE ON SCHEMA public TO nexus_retention, nexus_purge;
GRANT USAGE ON SCHEMA public TO nexus_dispatch;

-- bootstrap.sql sets nexus_owner's default privileges here. This script must NOT: they would be
-- applied to every object the transfer creates and add grants the migrations had removed. The
-- transfer brings the default privileges with it, after the objects (verified by the finish
-- script).
RESET ROLE;

-- Guard rails, as in bootstrap.sql.
ALTER ROLE nexus_app   SET statement_timeout = '30s';
ALTER ROLE nexus_app   SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE nexus_recon SET statement_timeout = '30s';
ALTER ROLE nexus_recon SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE nexus_owner SET lock_timeout = '10s';
ALTER ROLE nexus_purge SET statement_timeout = '60s';
ALTER ROLE nexus_purge SET idle_in_transaction_session_timeout = '120s';
ALTER ROLE nexus_purge SET lock_timeout = '10s';
