-- Initial state and idempotent call identities. Apply forward once.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE pam_migrator;
SET LOCAL search_path = pg_catalog, pg_temp;
SELECT pg_advisory_xact_lock(74105, 6);
DO $$
BEGIN
    IF current_database() <> 'pam_manager' OR NOT EXISTS (
        SELECT FROM pg_database WHERE datname = current_database() AND datdba = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'wrong manager database or owner';
    END IF;
END $$;
CREATE SCHEMA pam;
REVOKE ALL ON SCHEMA pam FROM PUBLIC;
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

CREATE TABLE pam.migrations (
    version integer PRIMARY KEY,
    name text UNIQUE NOT NULL,
    installed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- A trusted operator binds one dedicated database login to each tenant.
-- Never select a tenant from a request parameter or mutable session variable.
CREATE TABLE pam.tenants (
    tenant_id text PRIMARY KEY CHECK (tenant_id ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    login_oid oid UNIQUE NOT NULL
);
CREATE DOMAIN pam.sha256 AS text CHECK (VALUE ~ '^[0-9a-f]{64}$');

CREATE TABLE pam.runs (
    tenant_id text NOT NULL REFERENCES pam.tenants,
    run_id uuid NOT NULL DEFAULT gen_random_uuid(),
    request_id uuid NOT NULL,
    project text NOT NULL CHECK (project ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    request_sha256 pam.sha256 NOT NULL,
    PRIMARY KEY (tenant_id, run_id),
    UNIQUE (tenant_id, request_id)
);

CREATE TABLE pam.outbox (
    tenant_id text NOT NULL,
    delivery_id uuid NOT NULL DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL,
    call_id uuid NOT NULL,
    request_sha256 pam.sha256 NOT NULL,
    state text NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued','leased','in_flight','confirmed','unknown')),
    fence bigint NOT NULL DEFAULT 0 CHECK (fence >= 0),
    holder uuid,
    expires_at timestamptz,
    receipt_sha256 pam.sha256,
    PRIMARY KEY (tenant_id, delivery_id),
    UNIQUE (tenant_id, run_id, call_id),
    FOREIGN KEY (tenant_id, run_id) REFERENCES pam.runs,
    CHECK ((state = 'queued' AND fence = 0 AND holder IS NULL AND expires_at IS NULL)
        OR (state <> 'queued' AND fence > 0 AND holder IS NOT NULL AND expires_at IS NOT NULL)),
    CHECK ((state = 'confirmed') = (receipt_sha256 IS NOT NULL))
);
CREATE INDEX ready_delivery ON pam.outbox (tenant_id, expires_at, delivery_id)
    WHERE state IN ('queued', 'leased');

CREATE TABLE pam.events (
    tenant_id text NOT NULL,
    seq bigint GENERATED ALWAYS AS IDENTITY,
    delivery_id uuid NOT NULL,
    state text NOT NULL,
    fence bigint NOT NULL,
    holder uuid,
    expires_at timestamptz,
    receipt_sha256 pam.sha256,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, seq),
    UNIQUE (tenant_id, delivery_id, fence, state),
    FOREIGN KEY (tenant_id, delivery_id) REFERENCES pam.outbox
);
CREATE FUNCTION pam.record_event() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO pam.events (tenant_id, delivery_id, state, fence, holder, expires_at, receipt_sha256)
      VALUES (NEW.tenant_id, NEW.delivery_id, NEW.state, NEW.fence, NEW.holder,
              NEW.expires_at, NEW.receipt_sha256);
    RETURN NULL;
END $$;
CREATE TRIGGER record_delivery AFTER INSERT OR UPDATE ON pam.outbox
FOR EACH ROW EXECUTE FUNCTION pam.record_event();

CREATE FUNCTION pam.reject_event_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'events are append-only' USING ERRCODE = '55000';
END $$;
CREATE TRIGGER immutable_events BEFORE UPDATE OR DELETE OR TRUNCATE ON pam.events
FOR EACH STATEMENT EXECUTE FUNCTION pam.reject_event_change();

INSERT INTO pam.migrations VALUES (1, 'manager');
COMMIT;
