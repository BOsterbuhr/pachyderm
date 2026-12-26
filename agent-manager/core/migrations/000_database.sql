-- One-time provisioning on a fresh, dedicated PostgreSQL server.
-- Run as its bootstrap administrator, never on the Pachyderm server.
\set ON_ERROR_STOP on
DO $$
BEGIN
    IF current_database() <> 'postgres' OR current_setting('server_version_num')::int < 130000
       OR EXISTS (SELECT FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres') THEN
        RAISE EXCEPTION 'expected a fresh dedicated manager server (PostgreSQL 13+)';
    END IF;
END $$;
CREATE ROLE pam_migrator NOLOGIN;
CREATE ROLE pam_runtime NOLOGIN;
CREATE DATABASE pam_manager OWNER pam_migrator TEMPLATE template0;
REVOKE ALL ON DATABASE pam_manager FROM PUBLIC;
GRANT CONNECT ON DATABASE pam_manager TO pam_runtime;
\connect pam_manager
REVOKE ALL ON SCHEMA public FROM PUBLIC;
