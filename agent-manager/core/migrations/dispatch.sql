-- Optional dispatch RPC extension for a dedicated manager v2 database.
-- Install once before enabling the listener. No grants on native Pachyderm state.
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

CREATE TABLE pam.dispatch_ledgers (
    tenant_id text NOT NULL REFERENCES pam.tenants,
    project text NOT NULL CHECK (project ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'),
    ledger_id uuid NOT NULL,
    generation bigint NOT NULL CHECK (generation > 0),
    PRIMARY KEY (tenant_id, project),
    UNIQUE (tenant_id, ledger_id)
);

CREATE TABLE pam.dispatch_bindings (
    tenant_id text NOT NULL,
    project text NOT NULL,
    run_id uuid NOT NULL,
    attempt_id uuid NOT NULL,
    input_commit uuid NOT NULL,
    PRIMARY KEY (tenant_id, run_id),
    FOREIGN KEY (tenant_id, project) REFERENCES pam.dispatch_ledgers,
    FOREIGN KEY (tenant_id, run_id) REFERENCES pam.runs,
    UNIQUE (tenant_id, attempt_id),
    UNIQUE (project, input_commit)
);

-- Only the manager's dedicated functions can access these private tables.
-- The outbox retains its v2 grants.
CREATE TABLE pam.dispatch_events (
    tenant_id text NOT NULL,
    run_id uuid NOT NULL,
    state text NOT NULL CHECK (state IN ('bound','reserved','released','claimed','completed')),
    record_id uuid,
    execution text,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, run_id, state),
    FOREIGN KEY (tenant_id, run_id) REFERENCES pam.dispatch_bindings,
    UNIQUE (record_id),
    CHECK ((state IN ('reserved','released')) = (record_id IS NOT NULL)),
    CHECK ((state = 'completed') = (execution IS NOT NULL))
);
CREATE TRIGGER immutable_dispatch_bindings BEFORE UPDATE OR DELETE OR TRUNCATE ON pam.dispatch_bindings
FOR EACH STATEMENT EXECUTE FUNCTION pam.reject_event_change();
CREATE TRIGGER immutable_dispatch_events BEFORE UPDATE OR DELETE OR TRUNCATE ON pam.dispatch_events
FOR EACH STATEMENT EXECUTE FUNCTION pam.reject_event_change();

-- Generic v2 enqueue, lease and finish calls must not bypass the RPC protocol.
-- A transition must have its matching dispatch record in the same transaction.
CREATE FUNCTION pam.guard_dispatch() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF EXISTS (SELECT FROM pam.dispatch_bindings b
               WHERE b.tenant_id=NEW.tenant_id AND b.run_id=NEW.run_id)
       AND NOT EXISTS (
         SELECT FROM pam.dispatch_bindings b
           JOIN pam.dispatch_events rel USING (tenant_id, run_id)
           JOIN pam.dispatch_events step USING (tenant_id, run_id)
          WHERE b.tenant_id=NEW.tenant_id AND b.run_id=NEW.run_id AND b.attempt_id=NEW.call_id
            AND rel.state='released' AND rel.record_id=NEW.delivery_id
            AND step.state = CASE NEW.state WHEN 'queued' THEN 'released'
                                 WHEN 'leased' THEN 'claimed' WHEN 'in_flight' THEN 'claimed'
                                 WHEN 'confirmed' THEN 'completed' END
       ) THEN
        RAISE EXCEPTION 'reserved dispatch run' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER guard_dispatch BEFORE INSERT OR UPDATE ON pam.outbox
FOR EACH ROW EXECUTE FUNCTION pam.guard_dispatch();

CREATE FUNCTION pam.dispatch_writer(scope text, ledger uuid, initialize boolean) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
    writer bigint;
BEGIN
    IF initialize IS TRUE THEN
        INSERT INTO pam.dispatch_ledgers (tenant_id, project, ledger_id, generation)
          VALUES (tenant, scope, ledger, 1)
          ON CONFLICT DO NOTHING RETURNING generation INTO STRICT writer;
    ELSIF initialize IS FALSE THEN
        UPDATE pam.dispatch_ledgers SET generation=generation+1
          WHERE tenant_id=tenant AND project=scope AND ledger_id=ledger
          RETURNING generation INTO STRICT writer;
    ELSE
        RAISE NO_DATA_FOUND;
    END IF;
    RETURN writer;
END $$;

-- The trusted host validates and canonicalizes both JSON records. The binding
-- digest includes schema, tenant, project, dispatch, attempt, input, spec and
-- packet pins. Never allow an existing generic run to become a dispatch run.
CREATE FUNCTION pam.dispatch_rpc(
    scope text, ledger uuid, writer bigint, operation text, binding text,
    reservation_key uuid, delivery_key uuid, completion text
) RETURNS TABLE(reservation uuid, delivery uuid, claimed boolean, execution text, granted boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
    data jsonb := binding::jsonb;
    request_key uuid := (data->>'dispatch_id')::uuid;
    attempt uuid := (data->>'attempt_id')::uuid;
    input_key uuid := (data->>'input_commit')::uuid;
    pin pam.sha256 := encode(sha256(convert_to(binding, 'UTF8')), 'hex');
    run_key uuid;
    epoch bigint;
BEGIN
    -- Block takeover until commit. A stale REPEATABLE READ snapshot racing
    -- an ownership change fails closed.
    PERFORM 1 FROM pam.dispatch_ledgers
      WHERE tenant_id=tenant AND project=scope AND ledger_id=ledger AND generation=writer FOR SHARE;
    IF NOT FOUND OR data->>'tenant' IS DISTINCT FROM tenant OR data->>'project' IS DISTINCT FROM scope
       OR operation IS NULL OR operation NOT IN ('bind','register','release','claim','complete','inspect') THEN
        RAISE NO_DATA_FOUND;
    END IF;

    IF operation='bind' THEN
        INSERT INTO pam.runs (tenant_id, project, request_id, request_sha256)
          VALUES (tenant, scope, request_key, pin)
          ON CONFLICT (tenant_id, request_id) DO NOTHING RETURNING run_id INTO run_key;
        IF FOUND THEN
            INSERT INTO pam.dispatch_bindings VALUES (tenant, scope, run_key, attempt, input_key);
            INSERT INTO pam.dispatch_events (tenant_id, run_id, state) VALUES (tenant, run_key, 'bound');
        END IF;
    END IF;
    SELECT r.run_id INTO STRICT run_key FROM pam.runs r
      JOIN pam.dispatch_bindings b USING (tenant_id, run_id, project)
      JOIN pam.dispatch_events e USING (tenant_id, run_id)
     WHERE r.tenant_id=tenant AND r.project=scope AND r.request_id=request_key AND r.request_sha256=pin
       AND b.attempt_id=attempt AND b.input_commit=input_key AND e.state='bound'
       FOR UPDATE OF b;

    SELECT e.record_id INTO reservation FROM pam.dispatch_events e
      WHERE e.tenant_id=tenant AND e.run_id=run_key AND e.state='reserved';
    SELECT e.record_id INTO delivery FROM pam.dispatch_events e
      WHERE e.tenant_id=tenant AND e.run_id=run_key AND e.state='released';
    SELECT EXISTS (SELECT FROM pam.dispatch_events e
      WHERE e.tenant_id=tenant AND e.run_id=run_key AND e.state='claimed') INTO claimed;
    SELECT e.execution INTO execution FROM pam.dispatch_events e
      WHERE e.tenant_id=tenant AND e.run_id=run_key AND e.state='completed';
    granted := false;

    IF operation IN ('release','claim','complete')
       AND (reservation IS NULL OR reservation IS DISTINCT FROM reservation_key) THEN
        RAISE NO_DATA_FOUND;
    END IF;
    IF operation IN ('claim','complete')
       AND (delivery IS NULL OR delivery IS DISTINCT FROM delivery_key) THEN
        RAISE NO_DATA_FOUND;
    END IF;
    IF operation='register' AND reservation IS NULL THEN
        INSERT INTO pam.dispatch_events (tenant_id, run_id, state, record_id)
          VALUES (tenant, run_key, 'reserved', gen_random_uuid())
          RETURNING record_id INTO STRICT reservation;
    ELSIF operation='release' AND delivery IS NULL THEN
        INSERT INTO pam.dispatch_events (tenant_id, run_id, state, record_id)
          VALUES (tenant, run_key, 'released', gen_random_uuid())
          RETURNING record_id INTO STRICT delivery;
        INSERT INTO pam.outbox (tenant_id, run_id, delivery_id, call_id, request_sha256)
          VALUES (tenant, run_key, delivery, attempt,
                  encode(sha256(convert_to(binding || reservation::text, 'UTF8')), 'hex'));
    ELSIF operation='claim' AND NOT claimed THEN
        INSERT INTO pam.dispatch_events (tenant_id, run_id, state)
          VALUES (tenant, run_key, 'claimed');
        epoch := pam.lease(delivery, attempt, 300);
        PERFORM pam.begin_attempt(delivery, attempt, epoch);
        claimed := true;
        granted := true;
    ELSIF operation='complete' THEN
        IF NOT claimed OR completion IS NULL OR (execution IS NOT NULL AND execution <> completion) THEN
            RAISE NO_DATA_FOUND;
        END IF;
        IF execution IS NULL THEN
            INSERT INTO pam.dispatch_events (tenant_id, run_id, state, execution)
              VALUES (tenant, run_key, 'completed', completion)
              RETURNING dispatch_events.execution INTO STRICT execution;
            -- Reconcile a consumed, single-use claim even after its lease
            -- expired. This cannot regrant an attempt or change its holder.
            UPDATE pam.outbox SET state='confirmed',
                receipt_sha256=encode(sha256(convert_to(execution, 'UTF8')), 'hex')
              WHERE tenant_id=tenant AND run_id=run_key AND delivery_id=delivery
                AND call_id=attempt AND holder=attempt AND fence=1 AND state='in_flight';
            IF NOT FOUND THEN
                RAISE NO_DATA_FOUND;
            END IF;
        END IF;
    END IF;

    IF delivery IS NOT NULL AND NOT EXISTS (
        SELECT FROM pam.outbox o WHERE o.tenant_id=tenant AND o.run_id=run_key
          AND o.delivery_id=delivery AND o.call_id=attempt
          AND o.request_sha256=encode(sha256(convert_to(binding || reservation::text, 'UTF8')), 'hex')
          AND o.state=CASE WHEN execution IS NOT NULL THEN 'confirmed'
                           WHEN claimed THEN 'in_flight' ELSE 'queued' END
          AND (NOT claimed OR (o.fence=1 AND o.holder=attempt))
          AND o.receipt_sha256 IS NOT DISTINCT FROM encode(sha256(convert_to(execution, 'UTF8')), 'hex')
    ) THEN
        RAISE NO_DATA_FOUND;
    END IF;
    RETURN NEXT;
EXCEPTION WHEN unique_violation THEN
    RAISE NO_DATA_FOUND;
END $$;
GRANT EXECUTE ON FUNCTION pam.dispatch_writer(text,uuid,boolean),
    pam.dispatch_rpc(text,uuid,bigint,text,text,uuid,uuid,text) TO pam_runtime;
COMMIT;
