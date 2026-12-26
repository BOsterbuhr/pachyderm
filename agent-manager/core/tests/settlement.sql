-- Rollback-only privilege checks on a fresh manager, as tenant_shop.
-- The independent reviewer exercises observation from a different session.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = pg_catalog, pg_temp;
SET LOCAL statement_timeout = '5s';
DO $$
DECLARE
    pin pam.sha256 := repeat('a',64);
    reviewer oid := 'shop_auditor'::regrole;
BEGIN
    IF pam.startup(2)<>'shop' OR NOT has_schema_privilege(reviewer,'pam','USAGE')
       OR has_schema_privilege(reviewer,'pam','CREATE')
       OR NOT has_function_privilege(session_user,'pam.scale_outcome(uuid)','EXECUTE')
       OR EXISTS (SELECT FROM pg_proc p WHERE p.pronamespace='pam'::regnamespace
                    AND p.proname='scale_observe' AND (p.pronargs<>17 OR p.pronargdefaults<>0))
       OR EXISTS (SELECT FROM pg_proc p WHERE p.pronamespace='pam'::regnamespace
                    AND has_function_privilege(reviewer,p.oid,'EXECUTE')<>(p.proname='scale_observe'))
       OR EXISTS (SELECT FROM pg_class c WHERE c.relnamespace='pam'::regnamespace AND c.relkind='r'
                    AND has_table_privilege(reviewer,c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE'))
    THEN RAISE EXCEPTION 'unexpected settlement privileges'; END IF;

    BEGIN
        PERFORM pam.scale_observe(gen_random_uuid(),gen_random_uuid(),'pam-review',pin,pin,pin,pin,
                                  gen_random_uuid(),200,now(),now(),now(),
                                  gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),0,1);
        RAISE EXCEPTION 'manager observed its own attempt';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        PERFORM 1 FROM pam.scale_observations;
        RAISE EXCEPTION 'manager could read raw evidence';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        PERFORM 1 FROM pam.scale_reviewer;
        RAISE EXCEPTION 'manager could read the reviewer pin';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        PERFORM pam.review_result(gen_random_uuid());
        RAISE EXCEPTION 'manager could bypass outcome scoping';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END $$;
ROLLBACK;
