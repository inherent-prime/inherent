-- Least-privilege PostgreSQL role for the two running services (#335).
--
-- Run it as the role that runs the migrations (it owns the tables), after the
-- migrations, in one transaction:
--
--   psql "$ADMIN_DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction \
--     -f create_app_role.sql
--
-- Then set a password with `\password inherent_app`. The file holds none.
-- Safe to run again; it never changes an existing password.
-- Guide: docs/deploy/production.md, "Use a least-privilege database role".

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'inherent_app') THEN
        CREATE ROLE inherent_app LOGIN;
    ELSIF EXISTS (
        SELECT 1 FROM pg_roles r WHERE r.rolname = 'inherent_app' AND (
            r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
            OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid)
            OR EXISTS (SELECT 1 FROM pg_shdepend d WHERE d.deptype = 'o'
                       AND d.refclassid = 'pg_authid'::regclass AND d.refobjid = r.oid)
        )
    ) THEN
        -- Grants cannot limit such a role.
        RAISE EXCEPTION 'Role inherent_app already exists and is not a plain role'
            USING HINT = 'It must have no admin attributes (superuser, createrole, createdb, replication, bypassrls), be a member of no other role and own nothing. Fix or drop it, then run this file again.';
    END IF;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO inherent_app', current_database());
END
$$;

-- Start from nothing, in case the role was given more before.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM inherent_app;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM inherent_app;
REVOKE ALL ON SCHEMA public FROM inherent_app;

GRANT USAGE ON SCHEMA public TO inherent_app;

-- Rows only: no TRUNCATE, no DDL.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO inherent_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO inherent_app;

-- Tables that later migrations add. This covers only tables created by the
-- role running this file, so run it as the migration role.
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO inherent_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO inherent_app;

-- API keys: the services check keys, stamp last use, and revoke on workspace
-- purge. They never create keys, so a leaked service credential must not be
-- able to mint one or widen an existing one. Key creation is the bootstrap job.
REVOKE INSERT, UPDATE, DELETE ON api_keys FROM inherent_app;
GRANT UPDATE (status, last_used_at, updated_at) ON api_keys TO inherent_app;

-- A column grant cannot say which values are allowed, and reactivating a
-- revoked key is as bad as minting one.
CREATE OR REPLACE FUNCTION inherent_app_may_only_revoke_keys() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF current_user = 'inherent_app' THEN
        RAISE EXCEPTION 'permission denied: inherent_app may only revoke API keys'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END
$$;
DROP TRIGGER IF EXISTS trigger_inherent_app_may_only_revoke_keys ON api_keys;
CREATE TRIGGER trigger_inherent_app_may_only_revoke_keys
    BEFORE UPDATE ON api_keys FOR EACH ROW
    WHEN (NEW.status IS DISTINCT FROM OLD.status AND NEW.status IS DISTINCT FROM 'revoked')
    EXECUTE FUNCTION inherent_app_may_only_revoke_keys();
-- ALWAYS: a role allowed to set session_replication_role could skip it otherwise.
ALTER TABLE api_keys ENABLE ALWAYS TRIGGER trigger_inherent_app_may_only_revoke_keys;

DO $$
BEGIN
    -- Migration history belongs to the migration job.
    IF to_regclass('public._migrations') IS NOT NULL THEN
        REVOKE ALL ON _migrations FROM inherent_app;
        REVOKE ALL ON SEQUENCE _migrations_id_seq FROM inherent_app;
    END IF;

    -- Databases first created on PostgreSQL 14 or older let every role create
    -- tables in "public". Not changed here, because other roles may rely on it,
    -- but the role would not be what the guide promises.
    IF has_schema_privilege('inherent_app', 'public', 'CREATE') THEN
        RAISE EXCEPTION 'Every role can create tables in schema public, so inherent_app could too'
            USING HINT = 'Run: REVOKE CREATE ON SCHEMA public FROM PUBLIC; then run this file again. If another role needs it, grant CREATE to that role by name.';
    END IF;

    -- CREATE on the database allows new schemas and trusted extensions.
    IF has_database_privilege('inherent_app', current_database(), 'CREATE') THEN
        EXECUTE format('REVOKE CREATE ON DATABASE %I FROM inherent_app', current_database());
    END IF;
    IF has_database_privilege('inherent_app', current_database(), 'CREATE') THEN
        RAISE EXCEPTION 'inherent_app can create schemas in this database'
            USING HINT = format('As the database owner, run: REVOKE CREATE ON DATABASE %I FROM PUBLIC, inherent_app; then run this file again. If another role needs it, grant CREATE to that role by name.', current_database());
    END IF;
END
$$;
