-- =============================================================================================
-- Second half of deploy/postgres/bootstrap-managed.sql. Run it as the same account role, on the
-- same database, AFTER the schema has been transferred. It removes the temporary grants and
-- verifies the result. It is safe to run again.
-- =============================================================================================

DO $finish$
DECLARE
    bad      text;
    revision text;
BEGIN
    IF to_regclass('public.alembic_version') IS NULL THEN
        RAISE EXCEPTION 'the schema has not been transferred yet (no alembic_version table)';
    END IF;
    -- Read the revision as the owner, while this role may still act as it.
    IF pg_has_role(current_user, 'nexus_owner', 'SET') THEN
        SET LOCAL ROLE nexus_owner;
        SELECT version_num INTO revision FROM public.alembic_version;
        RESET ROLE;
        RAISE NOTICE 'schema at revision %', revision;
    END IF;

    EXECUTE format('REVOKE nexus_owner, nexus_ledger, nexus_retention, nexus_dispatch FROM %I',
                   current_user);
    EXECUTE format('REVOKE CREATE ON DATABASE %I FROM nexus_owner', current_database());

    -- The owner's default privileges arrived with the transfer (tables, sequences, functions).
    IF (SELECT count(*) FROM pg_default_acl d JOIN pg_namespace n ON n.oid = d.defaclnamespace
         WHERE d.defaclrole = 'nexus_owner'::regrole AND n.nspname = 'public') <> 3 THEN
        RAISE EXCEPTION 'nexus_owner''s default privileges are missing: the transfer is incomplete';
    END IF;

    -- Nothing in the application schema may belong to the account role.
    SELECT string_agg(c.relname, ', ') INTO bad
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'public' AND c.relowner = current_user::regrole
       AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e');
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'these objects are owned by the account role: %', bad;
    END IF;

    -- Elevated attributes, again, after the transfer.
    SELECT string_agg(rolname, ', ') INTO bad FROM pg_roles
     WHERE rolname LIKE 'nexus\_%'
       AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls);
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'these roles have elevated attributes and must not: %', bad;
    END IF;

    -- Memberships: exactly nexus_owner -> the three definer roles (SET, no INHERIT, no ADMIN),
    -- plus the account role's own ADMIN grants, which PostgreSQL does not let it remove.
    SELECT string_agg(format('%s in %s', m.member::regrole, m.roleid::regrole), ', ') INTO bad
      FROM pg_auth_members m
     WHERE (m.roleid::regrole::text LIKE 'nexus\_%' OR m.member::regrole::text LIKE 'nexus\_%')
       AND NOT (m.member = 'nexus_owner'::regrole
                AND m.roleid IN ('nexus_ledger'::regrole, 'nexus_retention'::regrole,
                                 'nexus_dispatch'::regrole)
                AND m.set_option AND NOT m.inherit_option AND NOT m.admin_option)
       AND NOT (m.member = current_user::regrole AND m.admin_option
                AND NOT m.inherit_option AND NOT m.set_option);
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'unexpected role memberships: %', bad;
    END IF;

    IF has_schema_privilege('public', 'public', 'CREATE')
       OR has_database_privilege('nexus_owner', current_database(), 'CREATE') THEN
        RAISE EXCEPTION 'CREATE on the schema or database is still granted too widely';
    END IF;
END
$finish$;
