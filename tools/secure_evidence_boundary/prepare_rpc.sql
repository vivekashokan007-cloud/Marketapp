-- REVIEW ONLY. Additive, isolated database rehearsal: no production deployment.
-- Authenticated public INVOKER routes call explicit, owner/device-checked private
-- DEFINER routes. Existing originals retain exact contracts and quotas. Their
-- client execute permissions are removed only by enforce.sql after rollout proof.
DO $$ BEGIN
 IF current_setting('market_radar.review_cutover',true) IS DISTINCT FROM 'isolated_fixture' THEN
  RAISE EXCEPTION 'ISOLATED_FIXTURE_REQUIRED';
 END IF;
 IF to_regclass('market_radar_access.legacy_writers') IS NULL THEN RAISE EXCEPTION 'VERIFIED_WRITER_REGISTRY_REQUIRED'; END IF;
END $$;
CREATE SCHEMA IF NOT EXISTS mr_legacy_secure;
REVOKE ALL ON SCHEMA mr_legacy_secure FROM PUBLIC, anon, authenticated;
GRANT USAGE ON SCHEMA mr_legacy_secure TO authenticated;
CREATE TABLE IF NOT EXISTS mr_legacy_secure.device_owners (
 device_key_hash text PRIMARY KEY REFERENCES pc2_private.ingest_devices(device_key_hash),
 owner_id uuid NOT NULL REFERENCES market_radar_access.legacy_writers(owner_id) ON DELETE CASCADE,
 verified_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 active boolean NOT NULL DEFAULT true
);
ALTER TABLE mr_legacy_secure.device_owners ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON mr_legacy_secure.device_owners FROM PUBLIC, anon, authenticated;
-- Never infer a mapping from a sole registered device or account. A privileged
-- operator validates proof-of-possession and approval out of band and inserts it.
CREATE OR REPLACE FUNCTION mr_legacy_secure.current_verified_owner()
RETURNS uuid LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path='' AS $$
DECLARE v_uid uuid := auth.uid(); v_sid text := auth.jwt()->>'session_id';
BEGIN
 IF v_uid IS NULL OR (auth.jwt()->>'is_anonymous') IS DISTINCT FROM 'false'
    OR v_sid IS NULL OR v_sid !~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$' THEN RETURN NULL; END IF;
 IF NOT EXISTS(SELECT 1 FROM market_radar_access.legacy_writers w WHERE w.owner_id=v_uid)
    OR NOT EXISTS(SELECT 1 FROM auth.sessions s WHERE s.id=v_sid::uuid AND s.user_id=v_uid AND (s.not_after IS NULL OR s.not_after>statement_timestamp())) THEN RETURN NULL; END IF;
 RETURN v_uid;
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.current_verified_owner() FROM PUBLIC, anon, authenticated;
CREATE OR REPLACE FUNCTION mr_legacy_secure.require_device(p_device_key text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
DECLARE v_uid uuid := mr_legacy_secure.current_verified_owner(); v_hash text;
BEGIN
 IF v_uid IS NULL OR p_device_key IS NULL OR p_device_key !~ '^[0-9a-f]{64}$' THEN
   RAISE EXCEPTION USING ERRCODE='PT403',MESSAGE='LEGACY_OWNER_DEVICE_REQUIRED'; END IF;
 v_hash := encode(sha256(convert_to(p_device_key,'UTF8')),'hex');
 PERFORM 1 FROM mr_legacy_secure.device_owners b JOIN pc2_private.ingest_devices d USING(device_key_hash)
   WHERE b.device_key_hash=v_hash AND b.owner_id=v_uid AND b.active AND d.active FOR SHARE OF b FOR UPDATE OF d;
 IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='PT403',MESSAGE='LEGACY_OWNER_DEVICE_REQUIRED'; END IF;
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.require_device(text) FROM PUBLIC, anon, authenticated;
-- Assert exact registered signature, return type, parameter names and no overloads.
DO $$ BEGIN
 IF NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.oid=to_regprocedure('public.capture_event_record(text,jsonb)') AND p.prosecdef AND p.prorettype='jsonb'::regtype AND p.proargnames=ARRAY['p_device_key','p_event']::text[] AND p.pronargdefaults=0)
 OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='capture_event_record')<>1 THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: capture_event_record'; END IF;
 IF NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.oid=to_regprocedure('public.ev_submit_decision(text,text)') AND p.prosecdef AND p.prorettype='jsonb'::regtype AND p.proargnames=ARRAY['p_device_key','p_envelope_text']::text[] AND p.pronargdefaults=0)
 OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='ev_submit_decision')<>1 THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: ev_submit_decision'; END IF;
 IF NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.oid=to_regprocedure('public.ev_submit_outcome(text,text,text)') AND p.prosecdef AND p.prorettype='jsonb'::regtype AND p.proargnames=ARRAY['p_device_key','p_decision_id','p_outcome_text']::text[] AND p.pronargdefaults=0)
 OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='ev_submit_outcome')<>1 THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: ev_submit_outcome'; END IF;
 IF NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.oid=to_regprocedure('public.paper_decision_menu_collector_status(text)') AND p.prosecdef AND p.prorettype='jsonb'::regtype AND p.proargnames=ARRAY['p_device_key']::text[] AND p.pronargdefaults=0)
 OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='paper_decision_menu_collector_status')<>1 THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: paper_decision_menu_collector_status'; END IF;
 IF NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.oid=to_regprocedure('public.paper_decision_menu_finalize(text,text,text)') AND p.prosecdef AND p.prorettype='jsonb'::regtype AND p.proargnames=ARRAY['p_device_key','p_menu_id','p_payload_sha256']::text[] AND p.pronargdefaults=0)
 OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='paper_decision_menu_finalize')<>1 THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: paper_decision_menu_finalize'; END IF;
 IF NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.oid=to_regprocedure('public.paper_decision_menu_ingest_candidates(text,text,text,jsonb)') AND p.prosecdef AND p.prorettype='jsonb'::regtype AND p.proargnames=ARRAY['p_device_key','p_menu_id','p_payload_sha256','p_rows']::text[] AND p.pronargdefaults=0)
 OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='paper_decision_menu_ingest_candidates')<>1 THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: paper_decision_menu_ingest_candidates'; END IF;
 IF NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.oid=to_regprocedure('public.paper_decision_menu_ingest_manifest(text,jsonb)') AND p.prosecdef AND p.prorettype='jsonb'::regtype AND p.proargnames=ARRAY['p_device_key','p_manifest']::text[] AND p.pronargdefaults=0)
 OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='paper_decision_menu_ingest_manifest')<>1 THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: paper_decision_menu_ingest_manifest'; END IF;
 IF NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.oid=to_regprocedure('public.pc2_ingest_compact_batch(text,jsonb,jsonb)') AND p.prosecdef AND p.prorettype='jsonb'::regtype AND p.proargnames=ARRAY['p_device_key','p_policy','p_batch']::text[] AND p.pronargdefaults=0)
 OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='pc2_ingest_compact_batch')<>1 THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: pc2_ingest_compact_batch'; END IF;
 IF NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.oid=to_regprocedure('public.pc2_ingest_device_status(text)') AND p.prosecdef AND p.prorettype='jsonb'::regtype AND p.proargnames=ARRAY['p_device_key']::text[] AND p.pronargdefaults=0)
 OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='pc2_ingest_device_status')<>1 THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: pc2_ingest_device_status'; END IF;
END $$;

CREATE OR REPLACE FUNCTION mr_legacy_secure.capture_event_record(p_device_key text, p_event jsonb) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.capture_event_record(p_device_key, p_event);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.capture_event_record(text,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.capture_event_record(text,jsonb) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_capture_event_record(p_device_key text, p_event jsonb) RETURNS jsonb LANGUAGE sql SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.capture_event_record(p_device_key, p_event)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_capture_event_record(text,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.mr_secure_capture_event_record(text,jsonb) TO authenticated;

CREATE OR REPLACE FUNCTION mr_legacy_secure.ev_submit_decision(p_device_key text, p_envelope_text text) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.ev_submit_decision(p_device_key, p_envelope_text);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.ev_submit_decision(text,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.ev_submit_decision(text,text) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_ev_submit_decision(p_device_key text, p_envelope_text text) RETURNS jsonb LANGUAGE sql SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.ev_submit_decision(p_device_key, p_envelope_text)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_ev_submit_decision(text,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.mr_secure_ev_submit_decision(text,text) TO authenticated;

CREATE OR REPLACE FUNCTION mr_legacy_secure.ev_submit_outcome(p_device_key text, p_decision_id text, p_outcome_text text) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.ev_submit_outcome(p_device_key, p_decision_id, p_outcome_text);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.ev_submit_outcome(text,text,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.ev_submit_outcome(text,text,text) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_ev_submit_outcome(p_device_key text, p_decision_id text, p_outcome_text text) RETURNS jsonb LANGUAGE sql SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.ev_submit_outcome(p_device_key, p_decision_id, p_outcome_text)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_ev_submit_outcome(text,text,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.mr_secure_ev_submit_outcome(text,text,text) TO authenticated;

CREATE OR REPLACE FUNCTION mr_legacy_secure.paper_decision_menu_collector_status(p_device_key text) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.paper_decision_menu_collector_status(p_device_key);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.paper_decision_menu_collector_status(text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.paper_decision_menu_collector_status(text) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_paper_decision_menu_collector_status(p_device_key text) RETURNS jsonb LANGUAGE sql SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.paper_decision_menu_collector_status(p_device_key)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_paper_decision_menu_collector_status(text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.mr_secure_paper_decision_menu_collector_status(text) TO authenticated;

CREATE OR REPLACE FUNCTION mr_legacy_secure.paper_decision_menu_finalize(p_device_key text, p_menu_id text, p_payload_sha256 text) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.paper_decision_menu_finalize(p_device_key, p_menu_id, p_payload_sha256);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.paper_decision_menu_finalize(text,text,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.paper_decision_menu_finalize(text,text,text) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_paper_decision_menu_finalize(p_device_key text, p_menu_id text, p_payload_sha256 text) RETURNS jsonb LANGUAGE sql SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.paper_decision_menu_finalize(p_device_key, p_menu_id, p_payload_sha256)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_paper_decision_menu_finalize(text,text,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.mr_secure_paper_decision_menu_finalize(text,text,text) TO authenticated;

CREATE OR REPLACE FUNCTION mr_legacy_secure.paper_decision_menu_ingest_candidates(p_device_key text, p_menu_id text, p_payload_sha256 text, p_rows jsonb) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.paper_decision_menu_ingest_candidates(p_device_key, p_menu_id, p_payload_sha256, p_rows);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.paper_decision_menu_ingest_candidates(text,text,text,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.paper_decision_menu_ingest_candidates(text,text,text,jsonb) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_paper_decision_menu_ingest_candidates(p_device_key text, p_menu_id text, p_payload_sha256 text, p_rows jsonb) RETURNS jsonb LANGUAGE sql SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.paper_decision_menu_ingest_candidates(p_device_key, p_menu_id, p_payload_sha256, p_rows)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_paper_decision_menu_ingest_candidates(text,text,text,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.mr_secure_paper_decision_menu_ingest_candidates(text,text,text,jsonb) TO authenticated;

CREATE OR REPLACE FUNCTION mr_legacy_secure.paper_decision_menu_ingest_manifest(p_device_key text, p_manifest jsonb) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.paper_decision_menu_ingest_manifest(p_device_key, p_manifest);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.paper_decision_menu_ingest_manifest(text,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.paper_decision_menu_ingest_manifest(text,jsonb) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_paper_decision_menu_ingest_manifest(p_device_key text, p_manifest jsonb) RETURNS jsonb LANGUAGE sql SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.paper_decision_menu_ingest_manifest(p_device_key, p_manifest)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_paper_decision_menu_ingest_manifest(text,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.mr_secure_paper_decision_menu_ingest_manifest(text,jsonb) TO authenticated;

CREATE OR REPLACE FUNCTION mr_legacy_secure.pc2_ingest_compact_batch(p_device_key text, p_policy jsonb, p_batch jsonb) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.pc2_ingest_compact_batch(p_device_key, p_policy, p_batch);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.pc2_ingest_compact_batch(text,jsonb,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.pc2_ingest_compact_batch(text,jsonb,jsonb) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_pc2_ingest_compact_batch(p_device_key text, p_policy jsonb, p_batch jsonb) RETURNS jsonb LANGUAGE sql SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.pc2_ingest_compact_batch(p_device_key, p_policy, p_batch)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_pc2_ingest_compact_batch(text,jsonb,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.mr_secure_pc2_ingest_compact_batch(text,jsonb,jsonb) TO authenticated;

CREATE OR REPLACE FUNCTION mr_legacy_secure.pc2_ingest_device_status(p_device_key text) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.pc2_ingest_device_status(p_device_key);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.pc2_ingest_device_status(text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.pc2_ingest_device_status(text) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_pc2_ingest_device_status(p_device_key text) RETURNS jsonb LANGUAGE sql SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.pc2_ingest_device_status(p_device_key)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_pc2_ingest_device_status(text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.mr_secure_pc2_ingest_device_status(text) TO authenticated;
