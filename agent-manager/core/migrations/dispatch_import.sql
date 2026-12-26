-- Optional provenance for a cold SQLite v4 import after dispatch.sql.
-- Only the migration owner can import. No runtime grants or restore RPCs.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE pam_migrator;
SET LOCAL search_path = pg_catalog, pg_temp;
SELECT pg_advisory_xact_lock(74105, 6);
DO $$
BEGIN
    IF current_database() <> 'pam_manager' OR
       (SELECT array_agg(version::text || ':' || name ORDER BY version) FROM pam.migrations)
       IS DISTINCT FROM ARRAY['1:manager','2:delivery'] THEN
        RAISE EXCEPTION 'expected manager version 2';
    END IF;
END $$;

CREATE TABLE pam.dispatch_imports (
    tenant_id text NOT NULL,
    project text NOT NULL,
    ledger_id uuid NOT NULL,
    source_sha256 pam.sha256 UNIQUE NOT NULL,
    source_generation bigint NOT NULL CHECK (source_generation > 0),
    dispatch_count bigint NOT NULL CHECK (dispatch_count > 0),
    event_count bigint NOT NULL CHECK (event_count BETWEEN dispatch_count AND 5 * dispatch_count),
    imported_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, project),
    FOREIGN KEY (tenant_id, project) REFERENCES pam.dispatch_ledgers,
    FOREIGN KEY (tenant_id, ledger_id) REFERENCES pam.dispatch_ledgers (tenant_id, ledger_id)
);
-- Events retain their original timestamps. The original sequence numbers
-- disambiguate concurrent dispatches even when the clock moved backwards.
CREATE TABLE pam.dispatch_import_rows (
    tenant_id text NOT NULL,
    project text NOT NULL,
    run_id uuid NOT NULL,
    binding text NOT NULL,
    source_sequences bigint[] NOT NULL CHECK (cardinality(source_sequences) BETWEEN 1 AND 5),
    PRIMARY KEY (tenant_id, run_id),
    FOREIGN KEY (tenant_id, project) REFERENCES pam.dispatch_imports,
    FOREIGN KEY (tenant_id, run_id) REFERENCES pam.dispatch_bindings
);
CREATE TRIGGER immutable_dispatch_imports BEFORE UPDATE OR DELETE OR TRUNCATE ON pam.dispatch_imports
FOR EACH STATEMENT EXECUTE FUNCTION pam.reject_event_change();
CREATE TRIGGER immutable_dispatch_import_rows BEFORE UPDATE OR DELETE OR TRUNCATE ON pam.dispatch_import_rows
FOR EACH STATEMENT EXECUTE FUNCTION pam.reject_event_change();
COMMIT;
