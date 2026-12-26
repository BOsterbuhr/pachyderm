-- Optional B24 extension for the dedicated v2 manager after suspension.sql.
-- One synthetic effect: CHG-1842, stage-01/shop/cart, U1/R1, 3 -> 5.
-- The host verifies signature, scope, identities, exact request and expiry.
-- Only its canonical signed envelope digest crosses this boundary.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE pam_migrator;
SET LOCAL search_path = pg_catalog, pg_temp;
SELECT pg_advisory_xact_lock(74105, 6);
DO $$
BEGIN
    IF current_database() <> 'pam_manager' OR
       (SELECT array_agg(version::text || ':' || name ORDER BY version) FROM pam.migrations)
       IS DISTINCT FROM ARRAY['1:manager','2:delivery'] OR
       to_regprocedure('pam.tree_authorize(uuid,uuid,pam.sha256,uuid,uuid)') IS NULL OR
       to_regprocedure('pam.tree_pause(uuid,boolean,uuid)') IS NULL THEN
        RAISE EXCEPTION 'expected manager version 2 with subtree suspension';
    END IF;
END $$;

CREATE TABLE pam.scale_bindings (
    tenant_id text NOT NULL CHECK (tenant_id='shop'),
    delivery_id uuid NOT NULL,
    call_id uuid NOT NULL,
    request_sha256 pam.sha256 NOT NULL,
    expires_unix bigint NOT NULL,
    PRIMARY KEY (tenant_id,delivery_id),
    UNIQUE (tenant_id,call_id),
    UNIQUE (tenant_id,request_sha256),
    FOREIGN KEY (tenant_id,delivery_id) REFERENCES pam.outbox
);
ALTER TABLE pam.scale_bindings ENABLE ROW LEVEL SECURITY;
CREATE TRIGGER immutable_scale_bindings BEFORE UPDATE OR DELETE OR TRUNCATE ON pam.scale_bindings
FOR EACH STATEMENT EXECUTE FUNCTION pam.reject_event_change();

-- A single durable row, independent of caller-selected project, run or call.
-- Advancing it also fences stale REPEATABLE READ snapshots across trees.
CREATE TABLE pam.scale_gate (
    tenant_id text PRIMARY KEY CHECK (tenant_id='shop'),
    generation bigint NOT NULL DEFAULT 0,
    delivery_id uuid,
    FOREIGN KEY (tenant_id,delivery_id) REFERENCES pam.scale_bindings
);
INSERT INTO pam.scale_gate (tenant_id) VALUES ('shop');
ALTER TABLE pam.scale_gate ENABLE ROW LEVEL SECURITY;

CREATE FUNCTION pam.scale_window(valid_until bigint) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    current_sec bigint := floor(extract(epoch FROM clock_timestamp()))::bigint;
BEGIN
    IF valid_until IS NULL OR valid_until<=current_sec OR valid_until>current_sec+300 THEN
        RAISE NO_DATA_FOUND;
    END IF;
END $$;

CREATE FUNCTION pam.scale_authorize(run_key uuid, call_key uuid, digest pam.sha256,
                                    approval uuid, expected_epoch uuid, valid_until bigint)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
    previous uuid;
    result uuid;
    prior_state text;
    matches boolean;
BEGIN
    IF tenant<>'shop' OR digest IS NULL OR call_key IS NULL OR approval IS NULL
       OR expected_epoch IS NULL THEN RAISE NO_DATA_FOUND; END IF;
    PERFORM pam.scale_window(valid_until);
    UPDATE pam.scale_gate SET generation=generation+1 WHERE tenant_id=tenant
      RETURNING delivery_id INTO STRICT previous;
    IF previous IS NOT NULL THEN
        SELECT o.state, o.run_id=run_key AND b.call_id=call_key AND b.request_sha256=digest
                        AND b.expires_unix=valid_until
          INTO STRICT prior_state,matches
          FROM pam.scale_bindings b JOIN pam.outbox o USING (tenant_id,delivery_id)
         WHERE b.tenant_id=tenant AND b.delivery_id=previous;
        -- Expiry, lease loss, a lost reply or a recorded outcome never make
        -- a new call safe. Only terminal pre-start revocation frees the gate.
        IF prior_state<>'revoked' AND matches IS NOT TRUE THEN RAISE NO_DATA_FOUND; END IF;
    END IF;

    IF previous IS NULL OR prior_state='revoked' THEN
        -- Serialize with generic admission on this root *before* checking
        -- for an existing grant. A generic delivery can never be upgraded.
        PERFORM pam.tree_touch(tenant,run_key,true,false);
        IF EXISTS (SELECT FROM pam.tree_grants WHERE tenant_id=tenant
                     AND run_id=run_key AND call_id=call_key) THEN
            RAISE NO_DATA_FOUND;
        END IF;
        result := pam.tree_authorize(run_key,call_key,digest,approval,expected_epoch);
        INSERT INTO pam.scale_bindings (tenant_id,delivery_id,call_id,request_sha256,expires_unix)
          VALUES (tenant,result,call_key,digest,valid_until) ON CONFLICT DO NOTHING;
        IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
        UPDATE pam.scale_gate SET delivery_id=result WHERE tenant_id=tenant;
    ELSE
        -- Recheck the exact original approval, epoch and active ancestry.
        result := pam.tree_authorize(run_key,call_key,digest,approval,expected_epoch);
        IF result IS DISTINCT FROM previous THEN RAISE NO_DATA_FOUND; END IF;
    END IF;
    PERFORM pam.scale_window(valid_until);
    RETURN result;
END $$;

-- Historical lookup is intentionally available after expiry and revocation.
-- A binding is evidence, never a lease or permission to send.
CREATE FUNCTION pam.scale_binding(delivery uuid)
RETURNS TABLE(approval_id uuid, epoch_id uuid, expires_unix bigint, request_sha256 pam.sha256)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
BEGIN
    RETURN QUERY SELECT g.approval_id,g.epoch_id,b.expires_unix,b.request_sha256
      FROM pam.scale_bindings b JOIN pam.outbox o USING (tenant_id,delivery_id,call_id,request_sha256)
      JOIN pam.tree_grants g USING (tenant_id,run_id,call_id,request_sha256)
     WHERE b.tenant_id=tenant AND b.delivery_id=delivery;
    IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
END $$;

-- A host-detected substitution consumes the original grant without a send.
-- Take the tree lock before the delivery lock, just like tree_pause.
CREATE FUNCTION pam.scale_reject(delivery uuid, digest pam.sha256)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
    node uuid;
BEGIN
    SELECT o.run_id INTO STRICT node FROM pam.scale_bindings b
      JOIN pam.outbox o USING (tenant_id,delivery_id,call_id,request_sha256)
      WHERE b.tenant_id=tenant AND b.delivery_id=delivery AND b.request_sha256=digest
        AND o.state IN ('queued','leased');
    PERFORM pam.tree_touch(tenant,node,false,false);
    UPDATE pam.outbox SET state='revoked', fence=fence+1, holder=NULL, expires_at=NULL
      WHERE tenant_id=tenant AND delivery_id=delivery AND run_id=node AND request_sha256=digest
        AND state IN ('queued','leased');
    IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
END $$;

-- Check after the v2 write, including re-lease and durable begin. An exception
-- rolls back the event and transition together. Never obstruct a late outcome.
CREATE FUNCTION pam.guard_scale() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    deadline bigint;
BEGIN
    SELECT expires_unix INTO deadline FROM pam.scale_bindings
      WHERE tenant_id=NEW.tenant_id AND delivery_id=NEW.delivery_id;
    IF FOUND THEN PERFORM pam.scale_window(deadline); END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER guard_scale AFTER UPDATE ON pam.outbox
FOR EACH ROW WHEN (NEW.tenant_id='shop' AND NEW.state IN ('leased','in_flight'))
EXECUTE FUNCTION pam.guard_scale();

GRANT EXECUTE ON FUNCTION pam.scale_authorize(uuid,uuid,pam.sha256,uuid,uuid,bigint),
    pam.scale_binding(uuid), pam.scale_reject(uuid,pam.sha256) TO pam_runtime;
COMMIT;
