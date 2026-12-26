-- Optional B24 extension on the dedicated v2 manager after dispatch and control.
-- Only new tree_open runs opt in. No external work belongs in these transactions.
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
       to_regclass('pam.control_runs') IS NULL OR to_regclass('pam.dispatch_bindings') IS NULL THEN
        RAISE EXCEPTION 'expected manager version 2 with dispatch and control';
    END IF;
END $$;

-- Compare the two v2 expressions on this server before widening either.
-- Terminal revocation needs neither a fabricated holder nor a retry deadline.
LOCK TABLE pam.outbox IN ACCESS EXCLUSIVE MODE;
CREATE TEMP TABLE expected_outbox (
    state text, fence bigint, holder uuid, expires_at timestamptz,
    CONSTRAINT outbox_state_check CHECK (state IN ('queued','leased','in_flight','confirmed','unknown')),
    CONSTRAINT outbox_check CHECK (
        (state = 'queued' AND fence = 0 AND holder IS NULL AND expires_at IS NULL)
        OR (state <> 'queued' AND fence > 0 AND holder IS NOT NULL AND expires_at IS NOT NULL))
) ON COMMIT DROP;
DO $$
BEGIN
    IF (SELECT count(*) FROM pg_constraint c JOIN pg_constraint e USING (conname)
         WHERE c.conrelid='pam.outbox'::regclass AND e.conrelid='pg_temp.expected_outbox'::regclass
           AND c.contype='c' AND c.convalidated
           AND pg_get_expr(c.conbin,c.conrelid)=pg_get_expr(e.conbin,e.conrelid)) <> 2 THEN
        RAISE EXCEPTION 'unexpected outbox constraints';
    END IF;
END $$;
ALTER TABLE pam.outbox DROP CONSTRAINT outbox_state_check, DROP CONSTRAINT outbox_check;
ALTER TABLE pam.outbox
    ADD CONSTRAINT outbox_state_check CHECK (
        state IN ('queued','leased','in_flight','confirmed','unknown','revoked')),
    ADD CONSTRAINT outbox_check CHECK (
        (state='queued' AND fence=0 AND holder IS NULL AND expires_at IS NULL)
        OR (state='revoked' AND fence>0 AND holder IS NULL AND expires_at IS NULL)
        OR (state NOT IN ('queued','revoked') AND fence>0 AND holder IS NOT NULL AND expires_at IS NOT NULL));

-- Immutable ancestry is constructed only from a committed parent or one
-- created in this transaction. The first element is the serialization row.
CREATE TABLE pam.tree_nodes (
    tenant_id text NOT NULL,
    run_id uuid NOT NULL,
    parent_id uuid,
    lineage uuid[] NOT NULL CHECK (cardinality(lineage)>0 AND lineage[cardinality(lineage)]=run_id),
    -- Separate root write contention from the approval epoch. A sibling's
    -- valid authorization must survive holds outside its own ancestry.
    generation bigint NOT NULL DEFAULT 0,
    epoch_id uuid NOT NULL DEFAULT gen_random_uuid() CHECK (epoch_id<>'00000000-0000-0000-0000-000000000000'),
    hold_id uuid CHECK (hold_id<>'00000000-0000-0000-0000-000000000000'),
    PRIMARY KEY (tenant_id,run_id),
    FOREIGN KEY (tenant_id,run_id) REFERENCES pam.runs,
    FOREIGN KEY (tenant_id,parent_id) REFERENCES pam.tree_nodes
);
CREATE INDEX tree_root ON pam.tree_nodes (tenant_id,(lineage[1]));
CREATE TABLE pam.tree_grants (
    tenant_id text NOT NULL,
    run_id uuid NOT NULL,
    call_id uuid NOT NULL,
    request_sha256 pam.sha256 NOT NULL,
    approval_id uuid NOT NULL,
    epoch_id uuid NOT NULL,
    PRIMARY KEY (tenant_id,run_id,call_id),
    UNIQUE (tenant_id,approval_id),
    FOREIGN KEY (tenant_id,run_id) REFERENCES pam.tree_nodes
);
CREATE TABLE pam.tree_holds (
    tenant_id text NOT NULL,
    run_id uuid NOT NULL,
    seq bigint GENERATED ALWAYS AS IDENTITY,
    paused boolean NOT NULL,
    hold_id uuid NOT NULL,
    epoch_id uuid NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,seq),
    FOREIGN KEY (tenant_id,run_id) REFERENCES pam.tree_nodes
);
ALTER TABLE pam.tree_nodes ENABLE ROW LEVEL SECURITY;
ALTER TABLE pam.tree_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE pam.tree_holds ENABLE ROW LEVEL SECURITY;
CREATE TRIGGER immutable_tree_grants BEFORE UPDATE OR DELETE OR TRUNCATE ON pam.tree_grants
FOR EACH STATEMENT EXECUTE FUNCTION pam.reject_event_change();
CREATE TRIGGER immutable_tree_holds BEFORE UPDATE OR DELETE OR TRUNCATE ON pam.tree_holds
FOR EACH STATEMENT EXECUTE FUNCTION pam.reject_event_change();

-- Private helper. Write the root even on an unchanged hold: an older
-- REPEATABLE READ transaction must conflict instead of trusting stale ancestry.
CREATE FUNCTION pam.tree_touch(scope text, node uuid, require_active boolean, outbox_locked boolean)
RETURNS uuid[] LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    route uuid[];
BEGIN
    SELECT lineage INTO STRICT route FROM pam.tree_nodes WHERE tenant_id=scope AND run_id=node;
    IF outbox_locked THEN
        -- v2 lease and begin already lock one delivery. Never wait for a
        -- concurrent pause that holds the root and needs that delivery.
        PERFORM 1 FROM pam.tree_nodes WHERE tenant_id=scope AND run_id=route[1]
          FOR NO KEY UPDATE NOWAIT;
    END IF;
    UPDATE pam.tree_nodes SET generation=generation+1 WHERE tenant_id=scope AND run_id=route[1];
    IF NOT FOUND OR (require_active AND EXISTS (
        SELECT FROM pam.tree_nodes WHERE tenant_id=scope AND run_id=ANY(route) AND hold_id IS NOT NULL
    )) THEN
        RAISE NO_DATA_FOUND;
    END IF;
    RETURN route;
EXCEPTION WHEN lock_not_available THEN
    RAISE serialization_failure;
END $$;

CREATE FUNCTION pam.tree_open(request_key uuid, project_name text, digest pam.sha256,
                              parent uuid DEFAULT NULL) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
    route uuid[] := '{}';
    result uuid;
BEGIN
    IF parent IS NOT NULL THEN
        PERFORM 1 FROM pam.runs WHERE tenant_id=tenant AND run_id=parent AND project=project_name;
        IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
        route := pam.tree_touch(tenant,parent,true,false);
    END IF;
    INSERT INTO pam.runs (tenant_id,request_id,project,request_sha256)
      VALUES (tenant,request_key,project_name,digest)
      ON CONFLICT (tenant_id,request_id) DO NOTHING RETURNING run_id INTO result;
    IF FOUND THEN
        -- The parent route length equals the new depth in edges. Charge
        -- capacity only for a new request, under the same root write lock.
        IF parent IS NOT NULL AND (cardinality(route)>32 OR
           (SELECT count(*) FROM pam.tree_nodes WHERE tenant_id=tenant AND lineage[1]=route[1])>=256)
        THEN
            RAISE NO_DATA_FOUND;
        END IF;
        INSERT INTO pam.tree_nodes (tenant_id,run_id,parent_id,lineage)
          VALUES (tenant,result,parent,array_append(route,result));
    ELSE
        -- A v2 or dispatch run cannot be retroactively enrolled.
        SELECT r.run_id INTO STRICT result FROM pam.runs r JOIN pam.tree_nodes n USING (tenant_id,run_id)
          WHERE r.tenant_id=tenant AND r.request_id=request_key AND r.project=project_name
            AND r.request_sha256=digest AND n.parent_id IS NOT DISTINCT FROM parent;
    END IF;
    RETURN result;
END $$;

-- Snapshot only. An inherited hold blocks work but is never a local resume token.
CREATE FUNCTION pam.tree_status(run_key uuid)
RETURNS TABLE(epoch_id uuid, hold_id uuid, blocked boolean)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
BEGIN
    RETURN QUERY SELECT n.epoch_id,n.hold_id,EXISTS (
        SELECT FROM pam.tree_nodes a
          WHERE a.tenant_id=tenant AND a.run_id=ANY(n.lineage) AND a.hold_id IS NOT NULL
    ) FROM pam.tree_nodes n WHERE n.tenant_id=tenant AND n.run_id=run_key;
    IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
END $$;

-- The host revalidates identity, expiry and approval of the canonical request.
-- It must carry the epoch captured at approval, never refresh it on retry.
-- This transaction spends its tenant-scoped reference once and binds the call.
CREATE FUNCTION pam.tree_authorize(run_key uuid, call_key uuid, digest pam.sha256,
                                   approval uuid, expected_epoch uuid)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
    result uuid;
BEGIN
    IF call_key IS NULL OR digest IS NULL OR approval IS NULL THEN RAISE NO_DATA_FOUND; END IF;
    PERFORM pam.tree_touch(tenant,run_key,true,false);
    PERFORM 1 FROM pam.tree_nodes
      WHERE tenant_id=tenant AND run_id=run_key AND epoch_id=expected_epoch;
    IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
    INSERT INTO pam.tree_grants (tenant_id,run_id,call_id,request_sha256,approval_id,epoch_id)
      VALUES (tenant,run_key,call_key,digest,approval,expected_epoch) ON CONFLICT DO NOTHING;
    IF FOUND THEN
        RETURN pam.enqueue(run_key,call_key,digest);
    END IF;
    SELECT o.delivery_id INTO STRICT result FROM pam.tree_grants g
      JOIN pam.outbox o USING (tenant_id,run_id,call_id,request_sha256)
      WHERE g.tenant_id=tenant AND g.run_id=run_key AND g.call_id=call_key
        AND g.request_sha256=digest AND g.approval_id=approval AND g.epoch_id=expected_epoch
        AND o.state<>'revoked';
    RETURN result;
END $$;

CREATE FUNCTION pam.guard_tree() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    -- Never classify a run invisible to an old snapshot as an ordinary run.
    IF TG_OP='INSERT' AND NOT EXISTS (
        SELECT FROM pam.runs WHERE tenant_id=NEW.tenant_id AND run_id=NEW.run_id
    ) THEN
        RAISE foreign_key_violation;
    END IF;
    IF NOT EXISTS (
        SELECT FROM pam.tree_nodes WHERE tenant_id=NEW.tenant_id AND run_id=NEW.run_id
    ) THEN
        RETURN NEW;
    END IF;
    IF NOT EXISTS (
        SELECT FROM pam.tree_grants g JOIN pam.tree_nodes n USING (tenant_id,run_id)
          WHERE g.tenant_id=NEW.tenant_id AND g.run_id=NEW.run_id
            AND g.call_id=NEW.call_id AND g.request_sha256=NEW.request_sha256
            AND (NEW.state NOT IN ('queued','leased','in_flight') OR g.epoch_id=n.epoch_id)
    ) THEN
        RAISE NO_DATA_FOUND;
    END IF;
    IF TG_OP='INSERT' THEN
        -- Only an unspent grant can reach enqueue. Exact retries must go
        -- through tree_authorize, which checks the original approval as well.
        IF EXISTS (SELECT FROM pam.outbox WHERE tenant_id=NEW.tenant_id
                     AND run_id=NEW.run_id AND call_id=NEW.call_id) THEN
            RAISE NO_DATA_FOUND;
        END IF;
    ELSIF NEW.state IN ('leased','in_flight') THEN
        PERFORM pam.tree_touch(NEW.tenant_id,NEW.run_id,true,true);
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER guard_tree BEFORE INSERT OR UPDATE ON pam.outbox
FOR EACH ROW EXECUTE FUNCTION pam.guard_tree();

CREATE FUNCTION pam.tree_pause(run_key uuid, paused boolean, expected_hold uuid DEFAULT NULL)
RETURNS TABLE(run_id uuid, delivery_id uuid, state text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant text := pam.startup(2);
    route uuid[];
    local_hold uuid;
BEGIN
    IF paused IS NULL OR paused<>(expected_hold IS NULL) THEN RAISE NO_DATA_FOUND; END IF;
    route := pam.tree_touch(tenant,run_key,false,false);
    SELECT n.hold_id INTO STRICT local_hold FROM pam.tree_nodes n
      WHERE n.tenant_id=tenant AND n.run_id=run_key;
    IF NOT paused AND expected_hold IS DISTINCT FROM local_hold THEN RAISE NO_DATA_FOUND; END IF;
    IF NOT paused OR local_hold IS NULL THEN
        -- One new epoch per node, including nested holds. Keep other local
        -- holds intact and preserve the consumed ID on the resume event.
        local_hold := coalesce(local_hold,gen_random_uuid());
        UPDATE pam.tree_nodes n SET epoch_id=gen_random_uuid(),
            hold_id=CASE WHEN n.run_id<>run_key THEN n.hold_id
                         WHEN tree_pause.paused THEN local_hold END
          WHERE n.tenant_id=tenant AND n.lineage[1]=route[1] AND run_key=ANY(n.lineage);
        INSERT INTO pam.tree_holds (tenant_id,run_id,paused,hold_id,epoch_id)
          SELECT tenant,run_key,tree_pause.paused,local_hold,n.epoch_id FROM pam.tree_nodes n
            WHERE n.tenant_id=tenant AND n.run_id=run_key;
    END IF;
    IF paused THEN
        -- The v2 event trigger records each terminal revocation. The existing
        -- v2 state predicates can never lease or begin these deliveries again.
        UPDATE pam.outbox o SET state='revoked', fence=o.fence+1, holder=NULL, expires_at=NULL
          FROM pam.tree_nodes n
         WHERE n.tenant_id=tenant AND n.lineage[1]=route[1] AND run_key=ANY(n.lineage)
           AND o.tenant_id=n.tenant_id AND o.run_id=n.run_id AND o.state IN ('queued','leased');
    END IF;
    -- A previously begun attempt can still finish within its original lease.
    -- Return the remaining uncertainty on pause, resume and exact retries.
    RETURN QUERY SELECT o.run_id,o.delivery_id,o.state FROM pam.outbox o
      JOIN pam.tree_nodes n USING (tenant_id,run_id)
     WHERE n.tenant_id=tenant AND n.lineage[1]=route[1] AND run_key=ANY(n.lineage)
       AND o.state IN ('in_flight','unknown') ORDER BY o.run_id,o.delivery_id;
END $$;

GRANT EXECUTE ON FUNCTION pam.tree_open(uuid,text,pam.sha256,uuid),
    pam.tree_status(uuid), pam.tree_authorize(uuid,uuid,pam.sha256,uuid,uuid),
    pam.tree_pause(uuid,boolean,uuid) TO pam_runtime;
COMMIT;
