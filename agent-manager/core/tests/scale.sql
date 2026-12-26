-- Synthetic signed-envelope digest stand-ins. Run as tenant_shop on a fresh
-- disposable manager. No transport, credentials, signed documents or effects.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ;
SET LOCAL search_path = pg_catalog, pg_temp;
SET LOCAL statement_timeout = '12s';
DO $$
DECLARE
    pin pam.sha256 := repeat('a',64);
    replacement pam.sha256 := repeat('b',64);
    other_pin pam.sha256 := repeat('c',64);
    root uuid := pam.tree_open(gen_random_uuid(),'pam-first',pin);
    leaf uuid := pam.tree_open(gen_random_uuid(),'pam-first',pin,root);
    other uuid := pam.tree_open(gen_random_uuid(),'pam-second',pin);
    epoch_a uuid;
    epoch_b uuid;
    call_a uuid := gen_random_uuid();
    approval_a uuid := gen_random_uuid();
    worker uuid := gen_random_uuid();
    deadline bigint := floor(extract(epoch FROM clock_timestamp()))::bigint+120;
    generic uuid;
    candidate uuid;
    next_candidate uuid;
    fence_a bigint;
BEGIN
    IF pam.startup(2)<>'shop'
       OR has_table_privilege('pam_runtime','pam.scale_gate','SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
       OR has_table_privilege('pam_runtime','pam.scale_bindings','SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
       OR has_function_privilege('pam_runtime','pam.scale_window(bigint)','EXECUTE') THEN
        RAISE EXCEPTION 'unexpected scale scope or permissions';
    END IF;
    SELECT epoch_id INTO STRICT epoch_a FROM pam.tree_status(leaf);
    SELECT epoch_id INTO STRICT epoch_b FROM pam.tree_status(other);
    generic := pam.tree_authorize(leaf,call_a,pin,approval_a,epoch_a);
    BEGIN
        PERFORM pam.scale_authorize(leaf,call_a,pin,approval_a,epoch_a,deadline);
        RAISE EXCEPTION 'adopted generic delivery';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    BEGIN
        PERFORM pam.scale_binding(generic);
        RAISE EXCEPTION 'generic binding';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    BEGIN
        PERFORM pam.scale_reject(generic,pin);
        RAISE EXCEPTION 'revoked generic delivery';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;

    call_a := gen_random_uuid();
    approval_a := gen_random_uuid();
    pin := repeat('d',64);
    BEGIN
        PERFORM pam.scale_authorize(leaf,call_a,pin,approval_a,epoch_a,deadline-120);
        RAISE EXCEPTION 'expired approval accepted';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    BEGIN
        PERFORM pam.scale_authorize(leaf,call_a,pin,approval_a,epoch_a,deadline+300);
        RAISE EXCEPTION 'approval lifetime too long';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    candidate := pam.scale_authorize(leaf,call_a,pin,approval_a,epoch_a,deadline);
    IF candidate IS DISTINCT FROM pam.scale_authorize(leaf,call_a,pin,approval_a,epoch_a,deadline)
       OR NOT EXISTS (SELECT FROM pam.scale_binding(candidate) b
                       WHERE b.approval_id=approval_a AND b.epoch_id=epoch_a
                         AND b.expires_unix=deadline AND b.request_sha256=pin) THEN
        RAISE EXCEPTION 'unstable scale binding';
    END IF;
    BEGIN
        PERFORM pam.scale_authorize(leaf,call_a,pin,approval_a,epoch_a,deadline+1);
        RAISE EXCEPTION 'approval extended';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    BEGIN
        PERFORM pam.scale_authorize(other,gen_random_uuid(),replacement,gen_random_uuid(),epoch_b,deadline);
        RAISE EXCEPTION 'cross-project duplicate';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    BEGIN
        PERFORM pam.scale_reject(candidate,replacement);
        RAISE EXCEPTION 'unmatched rejection';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    fence_a := pam.lease(candidate,worker,60);
    PERFORM pam.scale_reject(candidate,pin);
    IF NOT EXISTS (SELECT FROM pam.events WHERE delivery_id=candidate AND state='revoked'
                    AND fence=fence_a+1 AND holder IS NULL AND expires_at IS NULL)
       OR NOT EXISTS (SELECT FROM pam.scale_binding(candidate) WHERE request_sha256=pin) THEN
        RAISE EXCEPTION 'rejection history missing';
    END IF;
    BEGIN
        PERFORM pam.begin_attempt(candidate,worker,fence_a);
        RAISE EXCEPTION 'old owner survived';
    EXCEPTION WHEN SQLSTATE '55000' THEN NULL;
    END;
    BEGIN
        PERFORM pam.scale_reject(candidate,pin);
        RAISE EXCEPTION 'repeated rejection';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    BEGIN
        PERFORM pam.scale_authorize(other,call_a,replacement,gen_random_uuid(),epoch_b,deadline);
        RAISE EXCEPTION 'reused call';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    BEGIN
        PERFORM pam.scale_authorize(other,gen_random_uuid(),replacement,approval_a,epoch_b,deadline);
        RAISE EXCEPTION 'reused approval';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    BEGIN
        PERFORM pam.scale_authorize(other,gen_random_uuid(),pin,gen_random_uuid(),epoch_b,deadline);
        RAISE EXCEPTION 'reused signed envelope';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;

    next_candidate := pam.scale_authorize(other,gen_random_uuid(),replacement,gen_random_uuid(),epoch_b,deadline);
    PERFORM pam.tree_pause(other,true);
    IF NOT EXISTS (SELECT FROM pam.outbox WHERE delivery_id=next_candidate AND state='revoked') THEN
        RAISE EXCEPTION 'suspension did not revoke replacement';
    END IF;
    candidate := pam.scale_authorize(leaf,gen_random_uuid(),other_pin,gen_random_uuid(),epoch_a,deadline);
    fence_a := pam.lease(candidate,worker,60);
    PERFORM pam.begin_attempt(candidate,worker,fence_a);
    BEGIN
        PERFORM pam.scale_reject(candidate,other_pin);
        RAISE EXCEPTION 'released begun effect';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    PERFORM pam.finish_attempt(candidate,worker,fence_a,repeat('e',64));
    BEGIN
        PERFORM pam.scale_authorize(leaf,gen_random_uuid(),repeat('f',64),gen_random_uuid(),epoch_a,deadline);
        RAISE EXCEPTION 'replaced confirmed effect';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    IF (SELECT count(*) FROM pam.outbox WHERE run_id IN (leaf,other))<>4 THEN
        RAISE EXCEPTION 'unexpected scale delivery count';
    END IF;
END $$;
ROLLBACK;
