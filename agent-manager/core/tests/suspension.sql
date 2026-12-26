-- Disposable manager fixture. Run as a mapped tenant login after suspension.sql.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ;
SET LOCAL search_path = pg_catalog, pg_temp;
DO $$
DECLARE
    pin pam.sha256 := repeat('a',64);
    request_id uuid := gen_random_uuid();
    call_key uuid := gen_random_uuid();
    approval uuid := gen_random_uuid();
    worker uuid := gen_random_uuid();
    root uuid;
    child uuid;
    leaf uuid;
    ordinary uuid;
    queued uuid;
    leased uuid;
    started uuid;
    generation bigint;
    blocked integer;
    root_epoch uuid;
    child_epoch uuid;
    leaf_epoch uuid;
    root_hold uuid;
    child_hold uuid;
    active_epoch uuid;
BEGIN
    IF has_table_privilege('pam_runtime','pam.tree_nodes','SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
       OR has_table_privilege('pam_runtime','pam.tree_grants','SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
       OR has_table_privilege('pam_runtime','pam.tree_holds','SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
       OR has_function_privilege('pam_runtime','pam.tree_touch(text,uuid,boolean,boolean)','EXECUTE') THEN
        RAISE EXCEPTION 'private tree data accessible';
    END IF;
    root := pam.tree_open(request_id,'pam-tree',pin);
    child := pam.tree_open(gen_random_uuid(),'pam-tree',pin,root);
    leaf := pam.tree_open(gen_random_uuid(),'pam-tree',pin,child);
    IF root IS DISTINCT FROM pam.tree_open(request_id,'pam-tree',pin,NULL) THEN
        RAISE EXCEPTION 'tree retry mismatch';
    END IF;
    BEGIN
        PERFORM pam.tree_open(request_id,'pam-tree',pin,child);
        RAISE EXCEPTION 'parent changed';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    BEGIN
        PERFORM pam.tree_open(gen_random_uuid(),'foreign',pin,root);
        RAISE EXCEPTION 'cross project';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    request_id := gen_random_uuid();
    ordinary := pam.open_run(request_id,'pam-tree',pin);
    BEGIN
        PERFORM pam.tree_open(request_id,'pam-tree',pin);
        RAISE EXCEPTION 'ordinary run adopted';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    PERFORM pam.enqueue(ordinary,gen_random_uuid(),pin);
    BEGIN
        PERFORM pam.enqueue(leaf,call_key,pin);
        RAISE EXCEPTION 'generic enqueue';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;

    SELECT epoch_id INTO STRICT root_epoch FROM pam.tree_status(root);
    SELECT epoch_id INTO STRICT child_epoch FROM pam.tree_status(child);
    SELECT epoch_id INTO STRICT leaf_epoch FROM pam.tree_status(leaf);
    queued := pam.tree_authorize(leaf,call_key,pin,approval,leaf_epoch);
    IF queued IS DISTINCT FROM pam.tree_authorize(leaf,call_key,pin,approval,leaf_epoch) THEN
        RAISE EXCEPTION 'authorization retry mismatch';
    END IF;
    BEGIN
        PERFORM pam.tree_authorize(root,gen_random_uuid(),pin,approval,root_epoch);
        RAISE EXCEPTION 'approval reused across runs';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    leased := pam.tree_authorize(child,gen_random_uuid(),pin,gen_random_uuid(),child_epoch);
    generation := pam.lease(leased,worker,60);
    started := pam.tree_authorize(root,gen_random_uuid(),pin,gen_random_uuid(),root_epoch);
    PERFORM pam.begin_attempt(started,worker,pam.lease(started,worker,60));
    SELECT count(*) INTO blocked FROM pam.tree_pause(root,true) p
      WHERE p.run_id=root AND p.delivery_id=started AND p.state='in_flight';
    IF blocked<>1 OR (SELECT count(*) FROM pam.outbox WHERE delivery_id IN (queued,leased)
        AND state='revoked' AND holder IS NULL AND expires_at IS NULL)<>2
       OR (SELECT count(*) FROM pam.events WHERE delivery_id IN (queued,leased) AND state='revoked')<>2 THEN
        RAISE EXCEPTION 'incomplete subtree suspension';
    END IF;
    SELECT hold_id INTO STRICT root_hold FROM pam.tree_status(root);
    IF root_hold IS NULL OR NOT EXISTS (
        SELECT FROM pam.tree_status(leaf) s WHERE s.blocked AND s.hold_id IS NULL AND s.epoch_id<>leaf_epoch
    ) THEN RAISE EXCEPTION 'missing inherited hold'; END IF;
    PERFORM pam.finish_attempt(started,worker,1,NULL);
    PERFORM pam.tree_pause(child,true);
    SELECT hold_id INTO STRICT child_hold FROM pam.tree_status(child);
    SELECT count(*) INTO blocked FROM pam.tree_pause(root,false,root_hold) p
      WHERE p.delivery_id=started AND p.state='unknown';
    IF blocked<>1 THEN RAISE EXCEPTION 'unknown attempt lost'; END IF;
    SELECT epoch_id INTO STRICT active_epoch FROM pam.tree_status(leaf);
    BEGIN
        PERFORM pam.tree_authorize(leaf,gen_random_uuid(),pin,gen_random_uuid(),active_epoch);
        RAISE EXCEPTION 'nested hold lost';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    PERFORM pam.tree_pause(child,false,child_hold);
    SELECT epoch_id INTO STRICT active_epoch FROM pam.tree_status(leaf);
    BEGIN
        -- Never before presented, but issued under an earlier ancestor epoch.
        PERFORM pam.tree_authorize(leaf,gen_random_uuid(),pin,gen_random_uuid(),leaf_epoch);
        RAISE EXCEPTION 'old unspent approval accepted';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    BEGIN
        PERFORM pam.tree_authorize(leaf,gen_random_uuid(),pin,gen_random_uuid(),NULL);
        RAISE EXCEPTION 'missing epoch accepted';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    BEGIN
        PERFORM pam.begin_attempt(leased,worker,generation);
        RAISE EXCEPTION 'prior lease survived';
    EXCEPTION WHEN SQLSTATE '55000' THEN NULL;
    END;
    BEGIN
        PERFORM pam.tree_authorize(leaf,call_key,pin,approval,active_epoch);
        RAISE EXCEPTION 'revoked authorization revived';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    PERFORM pam.tree_authorize(leaf,gen_random_uuid(),pin,gen_random_uuid(),active_epoch);
END $$;

-- A delayed resume must not clear a newer hold or change a sibling epoch.
DO $$
DECLARE
    pin pam.sha256 := repeat('c',64);
    root uuid := pam.tree_open(gen_random_uuid(),'pam-holds',pin);
    child uuid := pam.tree_open(gen_random_uuid(),'pam-holds',pin,root);
    leaf uuid := pam.tree_open(gen_random_uuid(),'pam-holds',pin,child);
    sibling uuid := pam.tree_open(gen_random_uuid(),'pam-holds',pin,root);
    sibling_epoch uuid;
    before_epoch uuid;
    first_hold uuid;
    first_epoch uuid;
    after_epoch uuid;
BEGIN
    SELECT epoch_id INTO STRICT sibling_epoch FROM pam.tree_status(sibling);
    SELECT epoch_id INTO STRICT before_epoch FROM pam.tree_status(leaf);
    PERFORM pam.tree_pause(child,true);
    SELECT hold_id INTO STRICT first_hold FROM pam.tree_status(child);
    SELECT epoch_id INTO STRICT first_epoch FROM pam.tree_status(leaf);
    PERFORM pam.tree_pause(child,true);
    IF first_epoch=before_epoch OR (SELECT epoch_id FROM pam.tree_status(leaf))<>first_epoch
       OR (SELECT hold_id FROM pam.tree_status(child)) IS DISTINCT FROM first_hold THEN
        RAISE EXCEPTION 'unstable hold';
    END IF;
    BEGIN
        PERFORM pam.tree_pause(child,true,first_hold);
        RAISE EXCEPTION 'pause accepted a resume token';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    BEGIN
        PERFORM pam.tree_pause(child,false);
        RAISE EXCEPTION 'resume without token';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    PERFORM pam.tree_pause(child,false,first_hold);
    SELECT epoch_id INTO STRICT after_epoch FROM pam.tree_status(leaf);
    IF after_epoch IN (before_epoch,first_epoch) OR EXISTS (
        SELECT FROM pam.tree_status(child) WHERE blocked OR hold_id IS NOT NULL
    ) THEN RAISE EXCEPTION 'incomplete resume'; END IF;
    BEGIN
        PERFORM pam.tree_pause(child,false,first_hold);
        RAISE EXCEPTION 'hold consumed twice';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    PERFORM pam.tree_pause(child,true);
    BEGIN
        PERFORM pam.tree_pause(child,false,first_hold);
        RAISE EXCEPTION 'delayed resume accepted';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    IF NOT EXISTS (SELECT FROM pam.tree_status(child) WHERE blocked AND hold_id<>first_hold)
       OR NOT EXISTS (SELECT FROM pam.tree_status(leaf) WHERE blocked AND epoch_id<>after_epoch)
       OR (SELECT epoch_id FROM pam.tree_status(sibling))<>sibling_epoch THEN
        RAISE EXCEPTION 'unexpected subtree scope';
    END IF;
    PERFORM pam.tree_authorize(sibling,gen_random_uuid(),pin,gen_random_uuid(),sibling_epoch);
END $$;

-- Root plus 32 edges leaves room for 223 direct children before the cap.
DO $$
DECLARE
    pin pam.sha256 := repeat('b',64);
    root uuid := pam.tree_open(gen_random_uuid(),'pam-bounds',pin);
    tip uuid := root;
    previous uuid;
    request_key uuid;
    last_child uuid;
BEGIN
    FOR depth IN 1..32 LOOP
        previous := tip;
        request_key := gen_random_uuid();
        tip := pam.tree_open(request_key,'pam-bounds',pin,previous);
    END LOOP;
    IF tip IS DISTINCT FROM pam.tree_open(request_key,'pam-bounds',pin,previous) THEN
        RAISE EXCEPTION 'depth limit broke retry';
    END IF;
    BEGIN
        PERFORM pam.tree_open(gen_random_uuid(),'pam-bounds',pin,tip);
        RAISE EXCEPTION 'depth limit exceeded';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    FOR ordinal IN 1..223 LOOP
        request_key := gen_random_uuid();
        last_child := pam.tree_open(request_key,'pam-bounds',pin,root);
    END LOOP;
    IF last_child IS DISTINCT FROM pam.tree_open(request_key,'pam-bounds',pin,root) THEN
        RAISE EXCEPTION 'size limit broke retry';
    END IF;
    BEGIN
        PERFORM pam.tree_open(gen_random_uuid(),'pam-bounds',pin,root);
        RAISE EXCEPTION 'size limit exceeded';
    EXCEPTION WHEN no_data_found THEN NULL;
    END;
    IF (SELECT count(*) FROM pam.runs WHERE project='pam-bounds')<>256 THEN
        RAISE EXCEPTION 'failed allocation left a run';
    END IF;
END $$;
ROLLBACK;
