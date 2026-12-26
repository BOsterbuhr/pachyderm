-- Optional B08 extension after dispatch.sql. Only a fresh project can opt in.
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

ALTER TABLE pam.dispatch_ledgers ADD COLUMN control_revision pam.sha256;
CREATE TABLE pam.control_runs (
    tenant_id text NOT NULL,
    project text NOT NULL,
    request_key text NOT NULL CHECK (request_key ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'),
    dispatch_id uuid NOT NULL DEFAULT gen_random_uuid(),
    binding_sha256 pam.sha256,
    phase text NOT NULL DEFAULT 'submitted'
        CHECK (phase IN ('submitted','bound','reserved','released','claimed','completed')),
    suspended boolean NOT NULL DEFAULT false,
    PRIMARY KEY (tenant_id, project, request_key),
    UNIQUE (tenant_id, dispatch_id),
    FOREIGN KEY (tenant_id, project) REFERENCES pam.dispatch_ledgers
);
-- Only security-definer functions access this table. The login determines tenant.
ALTER TABLE pam.control_runs ENABLE ROW LEVEL SECURITY;

CREATE FUNCTION pam.control(scope text, ledger uuid, writer bigint, revision pam.sha256,
                            operation text, submit_key text, requested uuid)
RETURNS TABLE(id uuid, stage text, paused boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
    item pam.control_runs;
BEGIN
    IF operation='enroll' THEN
        UPDATE pam.dispatch_ledgers SET control_revision=revision
          WHERE tenant_id=tenant AND project=scope AND ledger_id=ledger AND generation=writer
            AND control_revision IS NULL
            AND NOT EXISTS (SELECT FROM pam.runs WHERE tenant_id=tenant AND project=scope);
    END IF;
    PERFORM 1 FROM pam.dispatch_ledgers
      WHERE tenant_id=tenant AND project=scope AND ledger_id=ledger AND generation=writer
        AND control_revision=revision FOR SHARE;
    IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;

    IF operation='enroll' THEN
        RETURN QUERY SELECT ledger, 'enrolled'::text, false;
        RETURN;
    ELSIF operation='submit' AND requested IS NULL AND submit_key IS NOT NULL THEN
        -- All requests have one approved goal, one unit and one pinned revision.
        INSERT INTO pam.control_runs(tenant_id,project,request_key)
          VALUES (tenant,scope,submit_key)
          ON CONFLICT (tenant_id,project,request_key) DO NOTHING;
        SELECT * INTO STRICT item FROM pam.control_runs
          WHERE tenant_id=tenant AND project=scope AND request_key=submit_key;
    ELSIF operation='suspend' AND submit_key IS NULL THEN
        UPDATE pam.control_runs SET suspended=true
          WHERE tenant_id=tenant AND project=scope AND dispatch_id=requested
            AND (phase<>'completed' OR suspended)
          RETURNING * INTO STRICT item;
    ELSIF operation='inspect' AND submit_key IS NULL THEN
        SELECT * INTO STRICT item FROM pam.control_runs
          WHERE tenant_id=tenant AND project=scope AND dispatch_id=requested;
    ELSE
        RAISE NO_DATA_FOUND;
    END IF;
    RETURN QUERY SELECT item.dispatch_id, item.phase, item.suspended;
END $$;

-- Generic v2 open_run must not create deliveries outside the admission gate.
-- The dispatch wrapper sets the exact binding digest before opening the run.
CREATE FUNCTION pam.control_binding() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    pin pam.sha256;
BEGIN
    SELECT control_revision INTO pin FROM pam.dispatch_ledgers
      WHERE tenant_id=NEW.tenant_id AND project=NEW.project FOR SHARE;
    IF pin IS NOT NULL AND NOT EXISTS (
        SELECT FROM pam.control_runs
          WHERE tenant_id=NEW.tenant_id AND project=NEW.project
            AND dispatch_id=NEW.request_id AND binding_sha256=NEW.request_sha256
    ) THEN
        RAISE NO_DATA_FOUND;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER control_binding BEFORE INSERT ON pam.runs
FOR EACH ROW EXECUTE FUNCTION pam.control_binding();

-- Preserve the dispatch ABI for every caller. Never expose the inner function.
ALTER FUNCTION pam.dispatch_rpc(text,uuid,bigint,text,text,uuid,uuid,text)
    RENAME TO dispatch_inner;
REVOKE ALL ON FUNCTION pam.dispatch_inner(text,uuid,bigint,text,text,uuid,uuid,text)
    FROM PUBLIC, pam_runtime;
CREATE FUNCTION pam.dispatch_rpc(
    scope text, ledger uuid, writer bigint, operation text, binding text,
    reservation_key uuid, delivery_key uuid, completion text
) RETURNS TABLE(reservation uuid, delivery uuid, claimed boolean, execution text, granted boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
    revision pam.sha256;
    item pam.control_runs;
    data jsonb := binding::jsonb;
    packet text;
    result record;
    next_phase text;
BEGIN
    SELECT control_revision INTO STRICT revision FROM pam.dispatch_ledgers
      WHERE tenant_id=tenant AND project=scope AND ledger_id=ledger AND generation=writer FOR SHARE;
    IF revision IS NOT NULL THEN
        -- Suspension and the single-use claim serialize on this row. Every
        -- transition modifies it so an earlier repeatable-read snapshot fails.
        SELECT * INTO STRICT item FROM pam.control_runs
          WHERE tenant_id=tenant AND project=scope
            AND dispatch_id=(data->>'dispatch_id')::uuid FOR UPDATE;
        IF item.suspended AND operation NOT IN ('complete','inspect') THEN
            RAISE NO_DATA_FOUND;
        END IF;
        IF operation='bind' THEN
            -- broker_step.TASK canonical digest. Restrict this program to the
            -- one synthetic task even if a caller supplies a different hash.
            packet := format('{"attempt_id":"%s","dispatch_id":"%s","project":"%s","schema":1,'
                             '"task_sha256":"2d15c6117ae1017509d789205679d7f9122118a01c09cd76d176a1e7829cc89a",'
                             '"tenant":"%s"}',data->>'attempt_id',data->>'dispatch_id',scope,tenant);
            IF data->>'packet_sha256' IS DISTINCT FROM encode(sha256(convert_to(packet,'UTF8')),'hex') THEN
                RAISE NO_DATA_FOUND;
            END IF;
            UPDATE pam.control_runs SET binding_sha256=encode(sha256(convert_to(binding,'UTF8')),'hex')
              WHERE tenant_id=tenant AND dispatch_id=item.dispatch_id AND binding_sha256 IS NULL;
        END IF;
    END IF;
    SELECT * INTO STRICT result FROM pam.dispatch_inner(
        scope,ledger,writer,operation,binding,reservation_key,delivery_key,completion);
    IF revision IS NOT NULL THEN
        next_phase := CASE WHEN result.execution IS NOT NULL THEN 'completed'
                           WHEN result.claimed THEN 'claimed'
                           WHEN result.delivery IS NOT NULL THEN 'released'
                           WHEN result.reservation IS NOT NULL THEN 'reserved'
                           ELSE 'bound' END;
        IF operation='inspect' AND item.phase<>next_phase THEN RAISE NO_DATA_FOUND; END IF;
        IF item.phase<>next_phase THEN
            UPDATE pam.control_runs SET phase=next_phase
              WHERE tenant_id=tenant AND dispatch_id=item.dispatch_id;
        END IF;
    END IF;
    RETURN QUERY SELECT result.reservation,result.delivery,result.claimed,result.execution,result.granted;
END $$;
GRANT EXECUTE ON FUNCTION pam.control(text,uuid,bigint,pam.sha256,text,text,uuid),
    pam.dispatch_rpc(text,uuid,bigint,text,text,uuid,uuid,text) TO pam_runtime;
COMMIT;
