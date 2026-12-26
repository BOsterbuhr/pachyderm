-- Optional B26 extension after scale.sql on the dedicated manager only.
-- A separate trusted reviewer verifies the signed ticket and target export.
-- The database binds its pins to the original CHG-1842 attempt. No delivery,
-- lease, event or scale gate is changed by settlement.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE pam_migrator;
SET LOCAL search_path = pg_catalog, pg_temp;
SELECT pg_advisory_xact_lock(74105, 6);

-- The auditor has no tenant login mapping, so validate the same v2 schema
-- independently of pam.startup. Pin the original login OID at installation.
CREATE FUNCTION pam.review_identity() RETURNS oid
LANGUAGE plpgsql STABLE SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    reviewer oid;
BEGIN
    IF current_database()<>'pam_manager' OR
       (SELECT array_agg(version::text || ':' || name ORDER BY version) FROM pam.migrations)
       IS DISTINCT FROM ARRAY['1:manager','2:delivery'] OR
       to_regprocedure('pam.scale_binding(uuid)') IS NULL THEN
        RAISE EXCEPTION 'expected manager version 2 with scale bindings' USING ERRCODE='55000';
    END IF;
    SELECT r.oid INTO reviewer FROM pg_roles r
      WHERE r.rolname='shop_auditor' AND r.rolcanlogin
        AND NOT (r.rolinherit OR r.rolsuper OR r.rolbypassrls OR r.rolcreaterole
                 OR r.rolcreatedb OR r.rolreplication)
        AND NOT EXISTS (SELECT FROM pg_auth_members m WHERE m.member=r.oid OR m.roleid=r.oid)
        AND NOT EXISTS (SELECT FROM pam.tenants t WHERE t.login_oid=r.oid);
    IF reviewer IS NULL THEN RAISE insufficient_privilege; END IF;
    RETURN reviewer;
END $$;

CREATE TABLE pam.scale_reviewer (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    reviewer_oid oid NOT NULL UNIQUE,
    generation bigint NOT NULL DEFAULT 0
);
INSERT INTO pam.scale_reviewer (reviewer_oid) VALUES (pam.review_identity());
ALTER TABLE pam.scale_reviewer ENABLE ROW LEVEL SECURITY;

-- Keep every distinct verified account, including contradictory observations
-- of the same event. Only a replay of the whole evidence tuple is a duplicate.
CREATE TABLE pam.scale_observations (
    tenant_id text NOT NULL CHECK (tenant_id='shop'),
    delivery_id uuid NOT NULL,
    reviewer_oid oid NOT NULL REFERENCES pam.scale_reviewer(reviewer_oid),
    start_seq bigint NOT NULL,
    issued_unix bigint NOT NULL,
    ticket_pin pam.sha256 NOT NULL,
    audit_pin pam.sha256 NOT NULL,
    event_id uuid NOT NULL,
    response integer NOT NULL CHECK (response IN (200,409,429)),
    window_start timestamptz NOT NULL,
    response_time timestamptz NOT NULL,
    window_end timestamptz NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,delivery_id,issued_unix,ticket_pin,audit_pin,event_id,response,
                 window_start,response_time,window_end),
    FOREIGN KEY (tenant_id,delivery_id) REFERENCES pam.scale_bindings
);
ALTER TABLE pam.scale_observations ENABLE ROW LEVEL SECURITY;
CREATE TRIGGER immutable_scale_observations BEFORE UPDATE OR DELETE OR TRUNCATE ON pam.scale_observations
FOR EACH STATEMENT EXECUTE FUNCTION pam.reject_event_change();

-- Private projection. Once two distinct records exist, neither wins. Joining
-- on a count of one also suppresses every detail for unknown and conflict.
CREATE FUNCTION pam.review_result(item uuid)
RETURNS TABLE(outcome text,response integer,ticket_pin pam.sha256,audit_pin pam.sha256,event_id uuid)
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    WITH records AS (
        SELECT o.response,o.ticket_pin,o.audit_pin,o.event_id FROM pam.scale_observations o
          WHERE o.tenant_id='shop' AND o.delivery_id=item LIMIT 2
    )
    SELECT CASE WHEN n=0 THEN 'unknown' WHEN n>1 THEN 'conflict'
                WHEN r.response=200 THEN 'applied' ELSE 'rejected' END,
           r.response,r.ticket_pin,r.audit_pin,r.event_id
      FROM (SELECT count(*) AS n FROM records) counts LEFT JOIN records r ON n=1
$$;

CREATE FUNCTION pam.scale_observe(
    delivery uuid, run_key uuid, project_name text, revision pam.sha256, digest pam.sha256,
    ticket_pin pam.sha256, audit_pin pam.sha256, event_id uuid, response integer,
    window_start timestamptz, response_time timestamptz, window_end timestamptz,
    signed_call uuid, signed_approval uuid, signed_epoch uuid, signed_issued bigint, signed_expires bigint
) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    reviewer oid;
    begun bigint;
BEGIN
    IF session_user<>'shop_auditor' THEN RAISE insufficient_privilege; END IF;
    reviewer := pam.review_identity();
    -- One fixed effect. An old REPEATABLE READ snapshot must conflict with a
    -- concurrent committed observation before it can report a clean result.
    UPDATE pam.scale_reviewer SET generation=generation+1 WHERE reviewer_oid=reviewer;
    IF NOT FOUND THEN RAISE insufficient_privilege; END IF;

    -- The historical grant survives later suspension and approval epoch changes.
    -- Numeric subtraction also handles untrusted bigint extremes without overflow.
    IF signed_issued IS NULL OR signed_expires IS NULL OR signed_issued<0
       OR signed_expires>253402300799
       OR signed_expires::numeric - signed_issued::numeric NOT BETWEEN 1 AND 300
    THEN RAISE NO_DATA_FOUND; END IF;
    SELECT e.seq INTO STRICT begun FROM pam.scale_bindings b
      JOIN pam.outbox o USING (tenant_id,delivery_id,call_id,request_sha256)
      JOIN pam.tree_grants g ON g.tenant_id=o.tenant_id AND g.run_id=o.run_id
                             AND g.call_id=o.call_id AND g.request_sha256=o.request_sha256
      JOIN pam.runs r ON r.tenant_id=o.tenant_id AND r.run_id=o.run_id
      JOIN pam.events e ON e.tenant_id=o.tenant_id AND e.delivery_id=o.delivery_id
                        AND e.fence=o.fence AND e.holder=o.holder AND e.expires_at=o.expires_at
                        AND e.state='in_flight'
     WHERE b.tenant_id='shop' AND b.delivery_id=delivery AND b.request_sha256=digest
       AND b.call_id=signed_call AND b.expires_unix=signed_expires
       AND g.approval_id=signed_approval AND g.epoch_id=signed_epoch
       AND o.state='unknown' AND r.run_id=run_key AND r.project=project_name
       AND r.request_sha256=revision AND ticket_pin IS NOT NULL AND audit_pin IS NOT NULL
       AND event_id<>'00000000-0000-0000-0000-000000000000' AND response IN (200,409,429)
       AND isfinite(window_start) AND isfinite(window_end) AND isfinite(response_time)
       AND signed_issued<=extract(epoch FROM e.recorded_at) AND extract(epoch FROM e.recorded_at)<signed_expires
       AND window_start<=e.recorded_at AND e.recorded_at<=response_time
       AND response_time<window_end AND window_end<=clock_timestamp();

    INSERT INTO pam.scale_observations
        (tenant_id,delivery_id,reviewer_oid,start_seq,issued_unix,ticket_pin,audit_pin,event_id,response,
         window_start,response_time,window_end)
      VALUES ('shop',delivery,reviewer,begun,signed_issued,ticket_pin,audit_pin,event_id,response,
              window_start,response_time,window_end) ON CONFLICT DO NOTHING;
    RETURN (SELECT outcome FROM pam.review_result(delivery));
END $$;

CREATE FUNCTION pam.scale_outcome(delivery uuid)
RETURNS TABLE(outcome text,response integer,ticket_pin pam.sha256,audit_pin pam.sha256,event_id uuid)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles r WHERE r.rolname=session_user AND r.rolcanlogin
                   AND NOT (r.rolsuper OR r.rolbypassrls)
                   AND pg_has_role(r.oid,'pam_runtime'::regrole,'MEMBER')
                   AND NOT pg_has_role(r.oid,'pam_migrator'::regrole,'MEMBER')
                   AND NOT EXISTS (SELECT FROM pam.scale_reviewer s WHERE s.reviewer_oid=r.oid))
    THEN RAISE insufficient_privilege; END IF;
    IF NOT EXISTS (SELECT FROM pam.scale_bindings WHERE tenant_id=tenant AND delivery_id=delivery)
    THEN RAISE NO_DATA_FOUND; END IF;
    RETURN QUERY SELECT * FROM pam.review_result(delivery);
END $$;

GRANT USAGE ON SCHEMA pam TO shop_auditor;
GRANT EXECUTE ON FUNCTION pam.scale_observe(uuid,uuid,text,pam.sha256,pam.sha256,pam.sha256,
    pam.sha256,uuid,integer,timestamptz,timestamptz,timestamptz,uuid,uuid,uuid,bigint,bigint)
    TO shop_auditor;
GRANT EXECUTE ON FUNCTION pam.scale_outcome(uuid) TO pam_runtime;
COMMIT;
