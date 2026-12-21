-- ROLLBACK for the additive mr_secure legacy routes (draft 2026-12-21).
-- Valid ONLY while the original nine RPCs still have their client grants (no enforce step has run).
-- Effect: the installed client returns to retain-on-404. No evidence row is touched. Never re-open anon writes here.
-- Apply rollback atomically. Refuse drift or partial enforcement on ANY original route.
DO $guard$
DECLARE sig text; expected_acl text[] := ARRAY['anon=X/postgres','authenticated=X/postgres','postgres=X/postgres','service_role=X/postgres']; actual_acl text[];
BEGIN
 FOREACH sig IN ARRAY ARRAY[
  'public.capture_event_record(text,jsonb)',
  'public.ev_submit_decision(text,text)',
  'public.ev_submit_outcome(text,text,text)',
  'public.paper_decision_menu_collector_status(text)',
  'public.paper_decision_menu_finalize(text,text,text)',
  'public.paper_decision_menu_ingest_candidates(text,text,text,jsonb)',
  'public.paper_decision_menu_ingest_manifest(text,jsonb)',
  'public.pc2_ingest_compact_batch(text,jsonb,jsonb)',
  'public.pc2_ingest_device_status(text)'
 ] LOOP
  IF to_regprocedure(sig) IS NULL THEN RAISE EXCEPTION 'MR_SECURE_ROLLBACK_REFUSED: original missing %',sig; END IF;
  SELECT array_agg(a::text ORDER BY a::text) INTO actual_acl FROM pg_proc p, unnest(p.proacl) a WHERE p.oid=to_regprocedure(sig);
  IF actual_acl IS DISTINCT FROM expected_acl THEN RAISE EXCEPTION 'MR_SECURE_ROLLBACK_REFUSED: original ACL changed %',sig; END IF;
 END LOOP;
END $guard$;
DROP FUNCTION IF EXISTS public.mr_secure_capture_event_record(text,jsonb);
DROP FUNCTION IF EXISTS public.mr_secure_ev_submit_decision(text,text);
DROP FUNCTION IF EXISTS public.mr_secure_ev_submit_outcome(text,text,text);
DROP FUNCTION IF EXISTS public.mr_secure_paper_decision_menu_collector_status(text);
DROP FUNCTION IF EXISTS public.mr_secure_paper_decision_menu_finalize(text,text,text);
DROP FUNCTION IF EXISTS public.mr_secure_paper_decision_menu_ingest_candidates(text,text,text,jsonb);
DROP FUNCTION IF EXISTS public.mr_secure_paper_decision_menu_ingest_manifest(text,jsonb);
DROP FUNCTION IF EXISTS public.mr_secure_pc2_ingest_compact_batch(text,jsonb,jsonb);
DROP FUNCTION IF EXISTS public.mr_secure_pc2_ingest_device_status(text);
DROP FUNCTION IF EXISTS mr_legacy_secure.capture_event_record(text,jsonb);
DROP FUNCTION IF EXISTS mr_legacy_secure.ev_submit_decision(text,text);
DROP FUNCTION IF EXISTS mr_legacy_secure.ev_submit_outcome(text,text,text);
DROP FUNCTION IF EXISTS mr_legacy_secure.paper_decision_menu_collector_status(text);
DROP FUNCTION IF EXISTS mr_legacy_secure.paper_decision_menu_finalize(text,text,text);
DROP FUNCTION IF EXISTS mr_legacy_secure.paper_decision_menu_ingest_candidates(text,text,text,jsonb);
DROP FUNCTION IF EXISTS mr_legacy_secure.paper_decision_menu_ingest_manifest(text,jsonb);
DROP FUNCTION IF EXISTS mr_legacy_secure.pc2_ingest_compact_batch(text,jsonb,jsonb);
DROP FUNCTION IF EXISTS mr_legacy_secure.pc2_ingest_device_status(text);
DROP FUNCTION IF EXISTS mr_legacy_secure.require_device(text);
DROP FUNCTION IF EXISTS mr_legacy_secure.current_verified_owner();
DROP TABLE IF EXISTS mr_legacy_secure.device_owners;   -- the operator-entered mapping (re-entered after re-apply)
DROP SCHEMA IF EXISTS mr_legacy_secure;
NOTIFY pgrst, 'reload schema';
