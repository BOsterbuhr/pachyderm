-- Expose only tenant-filtered reads and constrained transitions to the runtime.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE pam_migrator;
SET LOCAL search_path = pg_catalog, pg_temp;
SELECT pg_advisory_xact_lock(74105, 6);
DO $$
BEGIN
    IF current_database() <> 'pam_manager' OR
       (SELECT array_agg(version::text || ':' || name ORDER BY version) FROM pam.migrations)
       IS DISTINCT FROM ARRAY['1:manager'] THEN
        RAISE EXCEPTION 'expected manager version 1';
    END IF;
END $$;

CREATE FUNCTION pam.startup(expected integer) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text;
BEGIN
    IF current_database() <> 'pam_manager' OR expected IS DISTINCT FROM 2 OR
       (SELECT array_agg(version::text || ':' || name ORDER BY version) FROM pam.migrations)
       IS DISTINCT FROM ARRAY['1:manager','2:delivery'] THEN
        RAISE EXCEPTION 'incompatible manager schema' USING ERRCODE = '55000';
    END IF;
    -- Compare the exact login name. Casting a name through regrole can fold case.
    SELECT t.tenant_id INTO tenant
      FROM pam.tenants AS t JOIN pg_catalog.pg_roles AS r ON r.oid = t.login_oid
     WHERE r.rolname = session_user;
    IF tenant IS NULL THEN
        RAISE EXCEPTION 'unmapped manager login' USING ERRCODE = '42501';
    END IF;
    RETURN tenant;
END $$;

-- Each API call derives scope anew. A retry returns the original ID only for
-- an identical binding. Never execute remote I/O while holding this transaction.
CREATE FUNCTION pam.open_run(request_key uuid, project_name text, digest pam.sha256) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
    result uuid;
BEGIN
    INSERT INTO pam.runs (tenant_id, request_id, project, request_sha256)
      VALUES (tenant, request_key, project_name, digest)
      ON CONFLICT (tenant_id, request_id) DO NOTHING;
    SELECT run_id INTO STRICT result FROM pam.runs
      WHERE tenant_id = tenant AND request_id = request_key
        AND project = project_name AND request_sha256 = digest;
    RETURN result;
END $$;

CREATE FUNCTION pam.enqueue(run_key uuid, call_key uuid, digest pam.sha256) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
    result uuid;
BEGIN
    INSERT INTO pam.outbox (tenant_id, run_id, call_id, request_sha256)
      VALUES (tenant, run_key, call_key, digest)
      ON CONFLICT (tenant_id, run_id, call_id) DO NOTHING;
    SELECT delivery_id INTO STRICT result FROM pam.outbox
      WHERE tenant_id = tenant AND run_id = run_key AND call_id = call_key AND request_sha256 = digest;
    RETURN result;
END $$;

CREATE FUNCTION pam.lease(delivery uuid, worker uuid, seconds integer) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
    generation bigint;
BEGIN
    IF seconds IS NULL OR seconds NOT BETWEEN 1 AND 300 OR worker IS NULL THEN
        RAISE EXCEPTION 'invalid lease' USING ERRCODE = '22023';
    END IF;
    UPDATE pam.outbox
       SET state = 'leased', holder = worker, fence = fence + 1,
           expires_at = clock_timestamp() + seconds * interval '1 second'
     WHERE tenant_id = tenant AND delivery_id = delivery
       AND (state = 'queued' OR (state = 'leased' AND expires_at <= clock_timestamp()))
     RETURNING fence INTO STRICT generation;
    RETURN generation;
END $$;

-- Commit this transition *before* one remote attempt. A lost response or
-- expired lease after this point must never make a delivery eligible again.
CREATE FUNCTION pam.begin_attempt(delivery uuid, worker uuid, generation bigint) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
BEGIN
    UPDATE pam.outbox SET state = 'in_flight'
     WHERE tenant_id = tenant AND delivery_id = delivery AND state = 'leased'
       AND holder = worker AND fence = generation AND expires_at > clock_timestamp();
    IF NOT FOUND THEN
        RAISE EXCEPTION 'inactive lease' USING ERRCODE = '55000';
    END IF;
END $$;

CREATE FUNCTION pam.finish_attempt(delivery uuid, worker uuid, generation bigint, receipt pam.sha256)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
BEGIN
    UPDATE pam.outbox SET state = CASE WHEN receipt IS NULL THEN 'unknown' ELSE 'confirmed' END,
                          receipt_sha256 = receipt
     WHERE tenant_id = tenant AND delivery_id = delivery AND state = 'in_flight'
       AND holder = worker AND fence = generation AND expires_at > clock_timestamp();
    IF NOT FOUND THEN
        RAISE EXCEPTION 'inactive attempt' USING ERRCODE = '55000';
    END IF;
END $$;

ALTER TABLE pam.runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE pam.outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE pam.events ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_read ON pam.runs FOR SELECT TO pam_runtime USING (tenant_id = pam.startup(2));
CREATE POLICY tenant_read ON pam.outbox FOR SELECT TO pam_runtime USING (tenant_id = pam.startup(2));
CREATE POLICY tenant_read ON pam.events FOR SELECT TO pam_runtime USING (tenant_id = pam.startup(2));
GRANT USAGE ON SCHEMA pam TO pam_runtime;
GRANT SELECT ON pam.runs, pam.outbox, pam.events TO pam_runtime;
GRANT EXECUTE ON FUNCTION pam.startup(integer), pam.open_run(uuid,text,pam.sha256),
    pam.enqueue(uuid,uuid,pam.sha256), pam.lease(uuid,uuid,integer),
    pam.begin_attempt(uuid,uuid,bigint), pam.finish_attempt(uuid,uuid,bigint,pam.sha256)
    TO pam_runtime;
INSERT INTO pam.migrations VALUES (2, 'delivery');
COMMIT;
