-- Optional, one-time setup. Run as a PostgreSQL superuser in the Core database
-- after its migrations have run. Configure studiolo_app authentication separately.
-- Keep studiolo as the object owner and run migrations with it before starting
-- each Core release under studiolo_app, which can only read the Alembic revision.

BEGIN;

CREATE ROLE studiolo_app LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

GRANT USAGE ON SCHEMA public TO studiolo_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO studiolo_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO studiolo_app;
REVOKE INSERT, UPDATE, DELETE ON TABLE public.alembic_version FROM studiolo_app;

ALTER DEFAULT PRIVILEGES FOR ROLE studiolo IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO studiolo_app;
ALTER DEFAULT PRIVILEGES FOR ROLE studiolo IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO studiolo_app;

COMMIT;
