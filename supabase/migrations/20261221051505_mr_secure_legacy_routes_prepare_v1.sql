-- Market Radar: additive secure routes for the nine legacy evidence RPCs (PREPARE ONLY).
--
-- DRAFT 2026-12-21. Built from a read-only live catalog snapshot taken 2026-12-21 10:23 IST.
-- Apply only with explicit owner approval, after review and the PGlite rehearsal in this package.
--
-- What this does:
--   * Adds schema mr_legacy_secure: a device->owner mapping table (EMPTY) and owner/session/device checks.
--   * Adds nine SECURITY DEFINER gates  mr_legacy_secure.<rpc>(...)  that call the UNCHANGED originals.
--   * Adds nine SECURITY INVOKER routes public.mr_secure_<rpc>(...) - the exact names, argument names and
--     types the installed b566/b567 client already calls. EXECUTE: authenticated only.
-- What this deliberately does NOT do:
--   * It does not modify, revoke or re-grant any original public.<rpc> - legacy routes stay open (no enforce).
--   * It does not insert any device->owner mapping. Mapping is a separate, owner-approved operator step.
--     Until a verified mapping exists every secure call fails PT403, which the client keeps and retries.
--   * It does not touch storage, tables of evidence, Paper admission/account RPCs, or Auth settings.
-- Fails closed (whole migration aborts) if any original's signature, owner, security, search_path,
-- overload count or definition fingerprint differs from the snapshot.
-- Rollback (only while no enforce step has run): rollback_mr_secure_legacy_routes_v1.sql.

DO $guard$
DECLARE r record; v_md5 text; v_len int; BEGIN
 IF to_regclass('market_radar_access.legacy_writers') IS NULL THEN RAISE EXCEPTION 'MR_SECURE_PREREQ: legacy_writers missing'; END IF;
 IF to_regclass('pc2_private.ingest_devices') IS NULL THEN RAISE EXCEPTION 'MR_SECURE_PREREQ: ingest_devices missing'; END IF;
 IF (SELECT count(*) FROM information_schema.columns WHERE table_schema='auth' AND table_name='sessions' AND column_name IN ('id','user_id','not_after'))<>3 THEN RAISE EXCEPTION 'MR_SECURE_PREREQ: auth.sessions shape'; END IF;
 IF to_regprocedure('auth.uid()') IS NULL OR to_regprocedure('auth.jwt()') IS NULL THEN RAISE EXCEPTION 'MR_SECURE_PREREQ: auth.uid/jwt missing'; END IF;
 FOR r IN SELECT * FROM (VALUES
  ('capture_event_record','public.capture_event_record(text,jsonb)',ARRAY['p_device_key','p_event']::text[],'75a822ea8f93f25cca721a2ad6112d44',6419),
  ('ev_submit_decision','public.ev_submit_decision(text,text)',ARRAY['p_device_key','p_envelope_text']::text[],'5f9d12606cd4d47080e3a396cdf4dccf',5545),
  ('ev_submit_outcome','public.ev_submit_outcome(text,text,text)',ARRAY['p_device_key','p_decision_id','p_outcome_text']::text[],'40544d33f0f06a86bed9201b4b34fcc8',3405),
  ('paper_decision_menu_collector_status','public.paper_decision_menu_collector_status(text)',ARRAY['p_device_key']::text[],'215a5adbe1750a4cc01ca1a36a8ee6db',1089),
  ('paper_decision_menu_finalize','public.paper_decision_menu_finalize(text,text,text)',ARRAY['p_device_key','p_menu_id','p_payload_sha256']::text[],'7a65b743f40e93e71b1f760dae49e8ce',3603),
  ('paper_decision_menu_ingest_candidates','public.paper_decision_menu_ingest_candidates(text,text,text,jsonb)',ARRAY['p_device_key','p_menu_id','p_payload_sha256','p_rows']::text[],'1eb0ac39fe8e555a317d18f5496b69c7',5482),
  ('paper_decision_menu_ingest_manifest','public.paper_decision_menu_ingest_manifest(text,jsonb)',ARRAY['p_device_key','p_manifest']::text[],'ca2dd7f56b65c98cebed133e38bf675e',5092),
  ('pc2_ingest_compact_batch','public.pc2_ingest_compact_batch(text,jsonb,jsonb)',ARRAY['p_device_key','p_policy','p_batch']::text[],'ddb3832799a3533634e5a7c013e2805d',5747),
  ('pc2_ingest_device_status','public.pc2_ingest_device_status(text)',ARRAY['p_device_key']::text[],'f4328d200b905569f581e4f87fb9c96b',571)
 ) AS t(name, regp, argnames, md5, len) LOOP
  IF to_regprocedure(r.regp) IS NULL THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: % missing', r.name; END IF;
  IF (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname=r.name)<>1 THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: % overloaded', r.name; END IF;
  IF NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.oid=to_regprocedure(r.regp) AND p.prosecdef AND p.prorettype='jsonb'::regtype
     AND p.proargnames=r.argnames AND p.pronargdefaults=0 AND pg_get_userbyid(p.proowner)='postgres'
     AND p.proconfig=ARRAY['search_path=""']::text[]) THEN RAISE EXCEPTION 'RPC_SIGNATURE_DRIFT: % contract', r.name; END IF;
  IF (SELECT array_agg(a::text ORDER BY a::text) FROM pg_proc p, unnest(p.proacl) a WHERE p.oid=to_regprocedure(r.regp))
     IS DISTINCT FROM ARRAY['anon=X/postgres','authenticated=X/postgres','postgres=X/postgres','service_role=X/postgres']::text[] THEN
    RAISE EXCEPTION 'RPC_ACL_DRIFT: %',r.name;
  END IF;
  SELECT md5(pg_get_functiondef(to_regprocedure(r.regp))), length(pg_get_functiondef(to_regprocedure(r.regp))) INTO v_md5, v_len;
  IF v_md5<>r.md5 OR v_len<>r.len THEN RAISE EXCEPTION 'RPC_DEFINITION_DRIFT: % (%/% vs snapshot %/%)', r.name, v_md5, v_len, r.md5, r.len; END IF;
 END LOOP;
 -- Re-runnable, but never over foreign objects of the same name.
 IF EXISTS(SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname LIKE 'mr\_secure\_%' AND p.prosecdef) THEN RAISE EXCEPTION 'MR_SECURE_PREEXISTING_DEFINER_ROUTE'; END IF;
END $guard$;

CREATE SCHEMA IF NOT EXISTS mr_legacy_secure;
REVOKE ALL ON SCHEMA mr_legacy_secure FROM PUBLIC, anon, authenticated, service_role;
GRANT USAGE ON SCHEMA mr_legacy_secure TO authenticated;
COMMENT ON SCHEMA mr_legacy_secure IS 'Owner/session/device gates in front of the nine legacy evidence RPCs. Not exposed by PostgREST.';

CREATE TABLE IF NOT EXISTS mr_legacy_secure.device_owners (
 device_key_hash text PRIMARY KEY REFERENCES pc2_private.ingest_devices(device_key_hash),
 owner_id uuid NOT NULL REFERENCES market_radar_access.legacy_writers(owner_id) ON DELETE CASCADE,
 verified_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 active boolean NOT NULL DEFAULT true
);
ALTER TABLE mr_legacy_secure.device_owners ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON mr_legacy_secure.device_owners FROM PUBLIC, anon, authenticated, service_role;
COMMENT ON TABLE mr_legacy_secure.device_owners IS 'Operator-inserted only, after owner-approved proof of possession. Never inferred from a sole device or account.';

-- Verified, non-anonymous owner with a live Auth session, or NULL.
CREATE OR REPLACE FUNCTION mr_legacy_secure.current_verified_owner()
RETURNS uuid LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path='' AS $$
DECLARE v_uid uuid := auth.uid(); v_sid text := auth.jwt()->>'session_id';
BEGIN
 IF v_uid IS NULL OR (auth.jwt()->>'is_anonymous') IS DISTINCT FROM 'false'
    OR v_sid IS NULL OR v_sid !~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$' THEN RETURN NULL; END IF;
 IF NOT EXISTS(SELECT 1 FROM market_radar_access.legacy_writers w WHERE w.owner_id=v_uid)
    OR NOT EXISTS(SELECT 1 FROM auth.sessions s WHERE s.id=v_sid::uuid AND s.user_id=v_uid
                  AND (s.not_after IS NULL OR s.not_after>statement_timestamp())) THEN RETURN NULL; END IF;
 RETURN v_uid;
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.current_verified_owner() FROM PUBLIC, anon, authenticated, service_role;

-- Same key hash as every original (sha256 of the UTF-8 device key, lower hex). The device row is locked
-- FOR UPDATE, as the ingest original does, so a later lock of this row in the same call does not upgrade a shared lock.
-- Cross-client concurrency still needs operational monitoring.
CREATE OR REPLACE FUNCTION mr_legacy_secure.require_device(p_device_key text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
DECLARE v_uid uuid := mr_legacy_secure.current_verified_owner(); v_hash text;
BEGIN
 IF v_uid IS NULL OR p_device_key IS NULL OR p_device_key !~ '^[0-9a-f]{64}$' THEN
   RAISE EXCEPTION USING ERRCODE='PT403', MESSAGE='LEGACY_OWNER_DEVICE_REQUIRED'; END IF;
 v_hash := pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p_device_key,'UTF8')),'hex');
 PERFORM 1 FROM mr_legacy_secure.device_owners b JOIN pc2_private.ingest_devices d USING(device_key_hash)
   WHERE b.device_key_hash=v_hash AND b.owner_id=v_uid AND b.active AND d.active FOR SHARE OF b FOR UPDATE OF d;
 IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='PT403', MESSAGE='LEGACY_OWNER_DEVICE_REQUIRED'; END IF;
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.require_device(text) FROM PUBLIC, anon, authenticated, service_role;

-- capture_event_record
CREATE OR REPLACE FUNCTION mr_legacy_secure.capture_event_record(p_device_key text, p_event jsonb) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.capture_event_record(p_device_key, p_event);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.capture_event_record(text,jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.capture_event_record(text,jsonb) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_capture_event_record(p_device_key text, p_event jsonb) RETURNS jsonb LANGUAGE sql VOLATILE SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.capture_event_record(p_device_key, p_event)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_capture_event_record(text,jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.mr_secure_capture_event_record(text,jsonb) TO authenticated;
COMMENT ON FUNCTION public.mr_secure_capture_event_record(text,jsonb) IS 'Owner+session+mapped-device route to the unchanged public.capture_event_record. Authenticated only.';

-- ev_submit_decision
CREATE OR REPLACE FUNCTION mr_legacy_secure.ev_submit_decision(p_device_key text, p_envelope_text text) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.ev_submit_decision(p_device_key, p_envelope_text);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.ev_submit_decision(text,text) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.ev_submit_decision(text,text) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_ev_submit_decision(p_device_key text, p_envelope_text text) RETURNS jsonb LANGUAGE sql VOLATILE SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.ev_submit_decision(p_device_key, p_envelope_text)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_ev_submit_decision(text,text) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.mr_secure_ev_submit_decision(text,text) TO authenticated;
COMMENT ON FUNCTION public.mr_secure_ev_submit_decision(text,text) IS 'Owner+session+mapped-device route to the unchanged public.ev_submit_decision. Authenticated only.';

-- ev_submit_outcome
CREATE OR REPLACE FUNCTION mr_legacy_secure.ev_submit_outcome(p_device_key text, p_decision_id text, p_outcome_text text) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.ev_submit_outcome(p_device_key, p_decision_id, p_outcome_text);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.ev_submit_outcome(text,text,text) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.ev_submit_outcome(text,text,text) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_ev_submit_outcome(p_device_key text, p_decision_id text, p_outcome_text text) RETURNS jsonb LANGUAGE sql VOLATILE SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.ev_submit_outcome(p_device_key, p_decision_id, p_outcome_text)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_ev_submit_outcome(text,text,text) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.mr_secure_ev_submit_outcome(text,text,text) TO authenticated;
COMMENT ON FUNCTION public.mr_secure_ev_submit_outcome(text,text,text) IS 'Owner+session+mapped-device route to the unchanged public.ev_submit_outcome. Authenticated only.';

-- paper_decision_menu_collector_status
CREATE OR REPLACE FUNCTION mr_legacy_secure.paper_decision_menu_collector_status(p_device_key text) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.paper_decision_menu_collector_status(p_device_key);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.paper_decision_menu_collector_status(text) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.paper_decision_menu_collector_status(text) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_paper_decision_menu_collector_status(p_device_key text) RETURNS jsonb LANGUAGE sql VOLATILE SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.paper_decision_menu_collector_status(p_device_key)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_paper_decision_menu_collector_status(text) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.mr_secure_paper_decision_menu_collector_status(text) TO authenticated;
COMMENT ON FUNCTION public.mr_secure_paper_decision_menu_collector_status(text) IS 'Owner+session+mapped-device route to the unchanged public.paper_decision_menu_collector_status. Authenticated only.';

-- paper_decision_menu_finalize
CREATE OR REPLACE FUNCTION mr_legacy_secure.paper_decision_menu_finalize(p_device_key text, p_menu_id text, p_payload_sha256 text) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.paper_decision_menu_finalize(p_device_key, p_menu_id, p_payload_sha256);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.paper_decision_menu_finalize(text,text,text) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.paper_decision_menu_finalize(text,text,text) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_paper_decision_menu_finalize(p_device_key text, p_menu_id text, p_payload_sha256 text) RETURNS jsonb LANGUAGE sql VOLATILE SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.paper_decision_menu_finalize(p_device_key, p_menu_id, p_payload_sha256)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_paper_decision_menu_finalize(text,text,text) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.mr_secure_paper_decision_menu_finalize(text,text,text) TO authenticated;
COMMENT ON FUNCTION public.mr_secure_paper_decision_menu_finalize(text,text,text) IS 'Owner+session+mapped-device route to the unchanged public.paper_decision_menu_finalize. Authenticated only.';

-- paper_decision_menu_ingest_candidates
CREATE OR REPLACE FUNCTION mr_legacy_secure.paper_decision_menu_ingest_candidates(p_device_key text, p_menu_id text, p_payload_sha256 text, p_rows jsonb) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.paper_decision_menu_ingest_candidates(p_device_key, p_menu_id, p_payload_sha256, p_rows);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.paper_decision_menu_ingest_candidates(text,text,text,jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.paper_decision_menu_ingest_candidates(text,text,text,jsonb) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_paper_decision_menu_ingest_candidates(p_device_key text, p_menu_id text, p_payload_sha256 text, p_rows jsonb) RETURNS jsonb LANGUAGE sql VOLATILE SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.paper_decision_menu_ingest_candidates(p_device_key, p_menu_id, p_payload_sha256, p_rows)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_paper_decision_menu_ingest_candidates(text,text,text,jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.mr_secure_paper_decision_menu_ingest_candidates(text,text,text,jsonb) TO authenticated;
COMMENT ON FUNCTION public.mr_secure_paper_decision_menu_ingest_candidates(text,text,text,jsonb) IS 'Owner+session+mapped-device route to the unchanged public.paper_decision_menu_ingest_candidates. Authenticated only.';

-- paper_decision_menu_ingest_manifest
CREATE OR REPLACE FUNCTION mr_legacy_secure.paper_decision_menu_ingest_manifest(p_device_key text, p_manifest jsonb) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.paper_decision_menu_ingest_manifest(p_device_key, p_manifest);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.paper_decision_menu_ingest_manifest(text,jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.paper_decision_menu_ingest_manifest(text,jsonb) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_paper_decision_menu_ingest_manifest(p_device_key text, p_manifest jsonb) RETURNS jsonb LANGUAGE sql VOLATILE SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.paper_decision_menu_ingest_manifest(p_device_key, p_manifest)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_paper_decision_menu_ingest_manifest(text,jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.mr_secure_paper_decision_menu_ingest_manifest(text,jsonb) TO authenticated;
COMMENT ON FUNCTION public.mr_secure_paper_decision_menu_ingest_manifest(text,jsonb) IS 'Owner+session+mapped-device route to the unchanged public.paper_decision_menu_ingest_manifest. Authenticated only.';

-- pc2_ingest_compact_batch
CREATE OR REPLACE FUNCTION mr_legacy_secure.pc2_ingest_compact_batch(p_device_key text, p_policy jsonb, p_batch jsonb) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.pc2_ingest_compact_batch(p_device_key, p_policy, p_batch);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.pc2_ingest_compact_batch(text,jsonb,jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.pc2_ingest_compact_batch(text,jsonb,jsonb) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_pc2_ingest_compact_batch(p_device_key text, p_policy jsonb, p_batch jsonb) RETURNS jsonb LANGUAGE sql VOLATILE SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.pc2_ingest_compact_batch(p_device_key, p_policy, p_batch)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_pc2_ingest_compact_batch(text,jsonb,jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.mr_secure_pc2_ingest_compact_batch(text,jsonb,jsonb) TO authenticated;
COMMENT ON FUNCTION public.mr_secure_pc2_ingest_compact_batch(text,jsonb,jsonb) IS 'Owner+session+mapped-device route to the unchanged public.pc2_ingest_compact_batch. Authenticated only.';

-- pc2_ingest_device_status
CREATE OR REPLACE FUNCTION mr_legacy_secure.pc2_ingest_device_status(p_device_key text) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 PERFORM mr_legacy_secure.require_device(p_device_key);
 RETURN public.pc2_ingest_device_status(p_device_key);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.pc2_ingest_device_status(text) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.pc2_ingest_device_status(text) TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_pc2_ingest_device_status(p_device_key text) RETURNS jsonb LANGUAGE sql VOLATILE SECURITY INVOKER SET search_path='' AS $$
 SELECT mr_legacy_secure.pc2_ingest_device_status(p_device_key)
$$;
REVOKE ALL ON FUNCTION public.mr_secure_pc2_ingest_device_status(text) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.mr_secure_pc2_ingest_device_status(text) TO authenticated;
COMMENT ON FUNCTION public.mr_secure_pc2_ingest_device_status(text) IS 'Owner+session+mapped-device route to the unchanged public.pc2_ingest_device_status. Authenticated only.';

DO $post$ DECLARE r record; BEGIN
 FOR r IN SELECT * FROM (VALUES
  ('capture_event_record','text,jsonb'),
  ('ev_submit_decision','text,text'),
  ('ev_submit_outcome','text,text,text'),
  ('paper_decision_menu_collector_status','text'),
  ('paper_decision_menu_finalize','text,text,text'),
  ('paper_decision_menu_ingest_candidates','text,text,text,jsonb'),
  ('paper_decision_menu_ingest_manifest','text,jsonb'),
  ('pc2_ingest_compact_batch','text,jsonb,jsonb'),
  ('pc2_ingest_device_status','text')
 ) AS t(name, s) LOOP
  IF NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.oid=to_regprocedure('public.mr_secure_'||r.name||'('||r.s||')') AND NOT p.prosecdef
     AND pg_get_userbyid(p.proowner)='postgres' AND p.proacl::text='{postgres=X/postgres,authenticated=X/postgres}') THEN RAISE EXCEPTION 'MR_SECURE_POSTCHECK: public route %', r.name; END IF;
  IF NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.oid=to_regprocedure('mr_legacy_secure.'||r.name||'('||r.s||')') AND p.prosecdef
     AND pg_get_userbyid(p.proowner)='postgres' AND p.proacl::text='{postgres=X/postgres,authenticated=X/postgres}') THEN RAISE EXCEPTION 'MR_SECURE_POSTCHECK: gate %', r.name; END IF;
  -- Additive: the original keeps its existing client grants (enforce is a separate, later step).
  IF NOT has_function_privilege('anon','public.'||r.name||'('||r.s||')','EXECUTE') THEN RAISE EXCEPTION 'MR_SECURE_POSTCHECK: original % changed', r.name; END IF;
 END LOOP;
 IF (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname LIKE 'mr\_secure\_%')<>9 THEN RAISE EXCEPTION 'MR_SECURE_POSTCHECK: route count'; END IF;
 IF has_function_privilege('authenticated','mr_legacy_secure.require_device(text)','EXECUTE') OR has_table_privilege('authenticated','mr_legacy_secure.device_owners','SELECT') THEN RAISE EXCEPTION 'MR_SECURE_POSTCHECK: private exposure'; END IF;
END $post$;

NOTIFY pgrst, 'reload schema';
