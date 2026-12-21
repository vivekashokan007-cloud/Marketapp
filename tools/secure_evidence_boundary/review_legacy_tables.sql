-- REVIEW ONLY. Production catalog inventory, 19 Dec 2026. This is a narrow
-- single-verified-account write ACL, not historical row ownership or read privacy.
-- Review active legacy callers and external jobs before ANY live enforcement.
DO $$ DECLARE item record; rel regclass; cols text; seq text; gate text;
BEGIN
 IF current_setting('market_radar.review_cutover',true) IS DISTINCT FROM 'isolated_fixture' THEN RAISE EXCEPTION 'ISOLATED_FIXTURE_REQUIRED'; END IF;
 IF (SELECT count(*) FROM market_radar_access.legacy_writers)<>1 THEN RAISE EXCEPTION 'SHARED_LEGACY_REQUIRES_ONE_VERIFIED_WRITER'; END IF;
 -- Fail on new anonymous write/trigger privileges outside the reviewed inventory.
 IF EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind IN('r','p','v') AND (has_table_privilege('anon',c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER') OR has_any_column_privilege('anon',c.oid,'INSERT,UPDATE')) AND c.relname NOT IN ('ab_week1_decisions','ai_branch_proposals','ai_evaluation_examples','ai_evaluation_jobs','app_config','approved_branch_proposals','chain_slices','chain_snapshots','config_nf50_constituents','elephant_assessments','evaluator_brief_artifacts','evaluator_jobs','evaluator_proposals','evaluator_proposals_app_view','evaluator_verdict_artifacts','historical_option_candles','ml_brain_snapshots','ml_calibration_report','ml_context_percentile_history','ml_daily_accuracy','ml_daily_accuracy_lane','ml_decisions','ml_evaluation_outcomes','ml_evaluation_outcomes_s1','ml_generated_candidates','ml_models','ml_monthly_accuracy_lane','ml_monthly_summary','ml_option_chain_snapshots','ml_pc2_authority_decisions','ml_performance','ml_poll_sequences','ml_recommendation_outcomes','ml_recommendation_outcomes_s1','ml_rejected_candidate_outcomes','ml_weekly_accuracy','ml_weekly_accuracy_lane','position_ticks','premium_history','sandbox_orders','signal_reliability','teaching_sessions','teaching_snapshots','trade_log','trades_v2')) THEN RAISE EXCEPTION 'LEGACY_TABLE_INVENTORY_DRIFT'; END IF;
 FOR item IN SELECT * FROM (VALUES
('ab_week1_decisions','r','owner_rw'),
('ai_branch_proposals','r','owner_status_only'),
('ai_evaluation_examples','r','service_only'),
('ai_evaluation_jobs','r','service_only'),
('app_config','r','owner_rw'),
('approved_branch_proposals','r','service_only'),
('chain_slices','r','owner_append'),
('chain_snapshots','r','service_only'),
('config_nf50_constituents','r','service_only'),
('elephant_assessments','r','service_only'),
('evaluator_brief_artifacts','r','service_only'),
('evaluator_jobs','r','service_only'),
('evaluator_proposals','r','service_only'),
('evaluator_proposals_app_view','v','service_only'),
('evaluator_verdict_artifacts','r','service_only'),
('historical_option_candles','r','service_only'),
('ml_brain_snapshots','r','owner_append'),
('ml_calibration_report','v','service_only'),
('ml_context_percentile_history','r','owner_rw'),
('ml_daily_accuracy','r','owner_rw'),
('ml_daily_accuracy_lane','r','service_only'),
('ml_decisions','r','owner_rw'),
('ml_evaluation_outcomes','r','owner_rw'),
('ml_evaluation_outcomes_s1','r','service_only'),
('ml_generated_candidates','r','owner_append'),
('ml_models','r','owner_rw'),
('ml_monthly_accuracy_lane','r','service_only'),
('ml_monthly_summary','r','owner_rw'),
('ml_option_chain_snapshots','r','owner_rw'),
('ml_pc2_authority_decisions','r','owner_rw'),
('ml_performance','r','owner_rw'),
('ml_poll_sequences','r','owner_rw'),
('ml_recommendation_outcomes','r','owner_rw'),
('ml_recommendation_outcomes_s1','r','service_only'),
('ml_rejected_candidate_outcomes','r','owner_rw'),
('ml_weekly_accuracy','r','owner_rw'),
('ml_weekly_accuracy_lane','r','service_only'),
('position_ticks','r','owner_rw'),
('premium_history','r','service_only'),
('sandbox_orders','r','owner_append'),
('signal_reliability','r','service_only'),
('teaching_sessions','r','service_only'),
('teaching_snapshots','r','service_only'),
('trade_log','r','service_only'),
('trades_v2','r','owner_rw')
 ) AS v(tab,kind,mode) LOOP
  rel:=to_regclass(format('public.%I',item.tab));
  IF rel IS NULL OR NOT EXISTS(SELECT 1 FROM pg_class c WHERE c.oid=rel AND c.relkind::text=item.kind AND (c.relkind='v' OR c.relrowsecurity)) THEN RAISE EXCEPTION 'TABLE_OR_RLS_DRIFT: %',item.tab; END IF;
  -- A table ACL revoke alone misses column grants. Remove both (and DDL privileges).
  SELECT string_agg(format('%I',attname),',') INTO cols FROM pg_attribute WHERE attrelid=rel AND attnum>0 AND NOT attisdropped;
  EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE, TRIGGER, REFERENCES ON %s FROM PUBLIC, anon, authenticated',rel);
  IF cols IS NOT NULL THEN EXECUTE format('REVOKE INSERT(%s), UPDATE(%s), REFERENCES(%s) ON %s FROM PUBLIC, anon, authenticated',cols,cols,cols,rel); END IF;
  IF item.kind<>'v' THEN
   -- The guard checks current non-anonymous auth session and the server-owned verified writer registry.
   gate:='(select mr_legacy_secure.current_verified_owner()) is not null';
   EXECUTE format('DROP POLICY IF EXISTS mr_review_owner_write_insert ON %s',rel);
   EXECUTE format('DROP POLICY IF EXISTS mr_review_owner_write_update ON %s',rel);
   EXECUTE format('DROP POLICY IF EXISTS mr_review_owner_write_delete ON %s',rel);
   EXECUTE format('DROP POLICY IF EXISTS mr_review_owner_insert_allow ON %s',rel);
   EXECUTE format('DROP POLICY IF EXISTS mr_review_owner_update_allow ON %s',rel);
   EXECUTE format('DROP POLICY IF EXISTS mr_review_owner_read_allow ON %s',rel);
   EXECUTE format('CREATE POLICY mr_review_owner_write_insert ON %s AS RESTRICTIVE FOR INSERT TO authenticated WITH CHECK (%s)',rel,case when item.mode in ('owner_append','owner_rw') then gate else 'false' end);
   EXECUTE format('CREATE POLICY mr_review_owner_write_update ON %s AS RESTRICTIVE FOR UPDATE TO authenticated USING (%s) WITH CHECK (%s)',rel,case when item.mode in ('owner_rw','owner_status_only') then gate else 'false' end,case when item.mode='owner_rw' then gate when item.mode='owner_status_only' then gate||' and status in (''approved'',''rejected'')' else 'false' end);
   EXECUTE format('CREATE POLICY mr_review_owner_write_delete ON %s AS RESTRICTIVE FOR DELETE TO authenticated USING (false)',rel);
   IF item.mode IN ('owner_append','owner_rw','owner_status_only') THEN
    EXECUTE format('GRANT SELECT ON %s TO authenticated',rel);
    EXECUTE format('CREATE POLICY mr_review_owner_read_allow ON %s FOR SELECT TO authenticated USING (%s)',rel,gate);
   END IF;
   IF item.mode IN ('owner_append','owner_rw') THEN
    EXECUTE format('GRANT INSERT ON %s TO authenticated',rel);
    EXECUTE format('CREATE POLICY mr_review_owner_insert_allow ON %s FOR INSERT TO authenticated WITH CHECK (%s)',rel,gate);
    FOR seq IN SELECT pg_get_serial_sequence(format('public.%I',item.tab),a.attname) FROM pg_attribute a WHERE a.attrelid=rel AND a.attnum>0 AND NOT a.attisdropped LOOP
      IF seq IS NOT NULL THEN EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %s TO authenticated',seq); END IF;
    END LOOP;
   END IF;
   IF item.mode='owner_rw' THEN EXECUTE format('GRANT UPDATE ON %s TO authenticated',rel);
   ELSIF item.mode='owner_status_only' THEN EXECUTE format('GRANT UPDATE(status,approved_by,approved_at) ON %s TO authenticated',rel); END IF;
   IF item.mode IN ('owner_rw','owner_status_only') THEN EXECUTE format('CREATE POLICY mr_review_owner_update_allow ON %s FOR UPDATE TO authenticated USING (%s) WITH CHECK (%s)',rel,gate,gate); END IF;
  END IF;
  IF has_table_privilege('anon',rel,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES') OR has_any_column_privilege('anon',rel,'INSERT,UPDATE,REFERENCES') OR has_table_privilege('authenticated',rel,'DELETE,TRUNCATE,TRIGGER,REFERENCES') OR has_any_column_privilege('authenticated',rel,'REFERENCES') OR (item.mode='service_only' AND (has_any_column_privilege('authenticated',rel,'INSERT,UPDATE') OR has_table_privilege('authenticated',rel,'INSERT,UPDATE'))) THEN RAISE EXCEPTION 'INHERITED_WRITE_ACL_DRIFT: %',item.tab; END IF;
 END LOOP;
END $$;
-- Required execution of the private owner check by RLS policies (returns only current caller's own UID or NULL).
GRANT EXECUTE ON FUNCTION mr_legacy_secure.current_verified_owner() TO authenticated;
