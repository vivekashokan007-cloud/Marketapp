-- REVIEW ONLY; do not apply until actual installed-client compatibility, operator mapping and auth verification.
DO $$ DECLARE sig text; fn regprocedure; BEGIN
 IF current_setting('market_radar.review_cutover',true) IS DISTINCT FROM 'isolated_fixture' THEN RAISE EXCEPTION 'ISOLATED_FIXTURE_REQUIRED'; END IF;
 IF NOT EXISTS(SELECT 1 FROM pc2_private.ingest_devices d JOIN mr_legacy_secure.device_owners m USING(device_key_hash) WHERE d.active AND m.active)
 OR EXISTS(SELECT 1 FROM pc2_private.ingest_devices d WHERE d.active AND NOT EXISTS(SELECT 1 FROM mr_legacy_secure.device_owners m WHERE m.device_key_hash=d.device_key_hash AND m.active)) THEN RAISE EXCEPTION 'ACTIVE_DEVICE_MAPPING_INCOMPLETE'; END IF;
 FOREACH sig IN ARRAY ARRAY['capture_event_record(text,jsonb)',
 'ev_submit_decision(text,text)',
 'ev_submit_outcome(text,text,text)',
 'paper_decision_menu_collector_status(text)',
 'paper_decision_menu_finalize(text,text,text)',
 'paper_decision_menu_ingest_candidates(text,text,text,jsonb)',
 'paper_decision_menu_ingest_manifest(text,jsonb)',
 'pc2_ingest_compact_batch(text,jsonb,jsonb)',
 'pc2_ingest_device_status(text)'] LOOP
   fn := to_regprocedure('public.'||sig);
   IF fn IS NULL OR to_regprocedure('public.mr_secure_'||sig) IS NULL OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname=split_part(sig,'(',1))<>1 THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: %',sig; END IF;
   EXECUTE 'REVOKE EXECUTE ON FUNCTION public.'||sig||' FROM PUBLIC, anon, authenticated';
   EXECUTE 'GRANT EXECUTE ON FUNCTION public.'||sig||' TO service_role';
   IF has_function_privilege('anon',fn,'EXECUTE') OR has_function_privilege('authenticated',fn,'EXECUTE') OR NOT has_function_privilege('service_role',fn,'EXECUTE') THEN RAISE EXCEPTION 'RPC_INHERITED_PERMISSION_DRIFT: %',sig; END IF;
 END LOOP;
END $$;
