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
    END IF;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO inherent_app', current_database());
END
$$;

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

DO $$
BEGIN
    -- Migration history belongs to the migration job.
    IF to_regclass('public._migrations') IS NOT NULL THEN
        REVOKE ALL ON _migrations FROM inherent_app;
        REVOKE ALL ON SEQUENCE _migrations_id_seq FROM inherent_app;
    END IF;

    -- Databases first created on PostgreSQL 14 or older let every role create
    -- tables in "public". Not changed here: other roles may rely on it.
    IF has_schema_privilege('inherent_app', 'public', 'CREATE') THEN
        RAISE WARNING 'inherent_app can create tables in schema public. If nothing else relies on it, run: REVOKE CREATE ON SCHEMA public FROM PUBLIC;';
    END IF;
END
$$;
