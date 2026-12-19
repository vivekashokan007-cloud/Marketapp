-- Review-only containment, not live migration. Global historical reports
-- have no verified owner predicate. No new authenticated read grant is invented.
DO $$ DECLARE n text; c record; col record; BEGIN
 IF current_setting('market_radar.review_cutover',true) IS DISTINCT FROM 'isolated_fixture' THEN RAISE EXCEPTION 'ISOLATED_FIXTURE_REQUIRED'; END IF;
 FOR n IN SELECT unnest(ARRAY['evaluator_proposals_app_view','ml_calibration_report','mat_view_daily_leg_counts']) LOOP
   SELECT relkind,oid INTO c FROM pg_class WHERE oid=to_regclass('public.'||n);
   IF NOT FOUND OR c.relkind<>(CASE WHEN n='mat_view_daily_leg_counts' THEN 'm'::"char" ELSE 'v'::"char" END) THEN RAISE EXCEPTION 'ADVISOR_OBJECT_DRIFT: %',n; END IF;
   IF c.relkind='v' THEN EXECUTE format('ALTER VIEW public.%I SET (security_invoker=true)',n); END IF;
   EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC, anon, authenticated',n);
   FOR col IN SELECT attname FROM pg_attribute WHERE attrelid=c.oid AND attnum>0 AND NOT attisdropped LOOP
     EXECUTE format('REVOKE SELECT (%I) ON TABLE public.%I FROM PUBLIC, anon, authenticated',col.attname,n);
     IF c.relkind='v' THEN
       EXECUTE format('REVOKE INSERT (%I), UPDATE (%I), REFERENCES (%I) ON TABLE public.%I FROM PUBLIC, anon, authenticated',col.attname,col.attname,col.attname,n);
     END IF;
   END LOOP;
   EXECUTE format('GRANT SELECT ON TABLE public.%I TO service_role',n);
   IF has_table_privilege('anon',c.oid,'SELECT') OR has_table_privilege('authenticated',c.oid,'SELECT')
      OR has_any_column_privilege('anon',c.oid,'SELECT') OR has_any_column_privilege('authenticated',c.oid,'SELECT')
      OR NOT has_table_privilege('service_role',c.oid,'SELECT') THEN RAISE EXCEPTION 'ADVISOR_INHERITED_GRANT: %',n; END IF;
 END LOOP;
 -- Actual inspected bodies are only NEW.updated_at := timezone('utc',now())
 -- and NEW.updated_at := now(). Pin pg_catalog without changing behavior.
 IF NOT EXISTS(SELECT 1 FROM pg_proc WHERE oid=to_regprocedure('public.touch_updated_at()') AND prorettype='trigger'::regtype AND prolang=(SELECT oid FROM pg_language WHERE lanname='plpgsql'))
 OR NOT EXISTS(SELECT 1 FROM pg_proc WHERE oid=to_regprocedure('public.ab_week1_decisions_set_updated_at()') AND prorettype='trigger'::regtype AND prolang=(SELECT oid FROM pg_language WHERE lanname='plpgsql')) THEN RAISE EXCEPTION 'ADVISOR_TRIGGER_SIGNATURE_DRIFT'; END IF;
 ALTER FUNCTION public.touch_updated_at() SET search_path=pg_catalog;
 ALTER FUNCTION public.ab_week1_decisions_set_updated_at() SET search_path=pg_catalog;
END $$;
