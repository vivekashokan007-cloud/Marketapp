-- Read-only post-apply checks (no ids or payloads are returned).
begin transaction read only; set local statement_timeout='8s';
select now() at time zone 'Asia/Kolkata' observed_ist,
 (select count(*) from pg_proc p join pg_namespace n on n.oid=p.pronamespace where n.nspname='public' and p.proname like 'mr\_secure\_%') secure_routes_expect_9,
 (select count(*) from pg_proc p join pg_namespace n on n.oid=p.pronamespace where n.nspname='public' and p.proname like 'mr\_secure\_%' and not p.prosecdef and p.proacl::text='{postgres=X/postgres,authenticated=X/postgres}') secure_routes_authenticated_only_expect_9,
 (select count(*) from pg_proc p join pg_namespace n on n.oid=p.pronamespace where n.nspname='public' and p.proname like 'mr\_secure\_%' and has_function_privilege('anon',p.oid,'EXECUTE')) anon_exec_secure_expect_0,
 (select count(*) from pg_proc p join pg_namespace n on n.oid=p.pronamespace where n.nspname='public' and p.proname in ('capture_event_record','ev_submit_decision','ev_submit_outcome','paper_decision_menu_collector_status','paper_decision_menu_finalize','paper_decision_menu_ingest_candidates','paper_decision_menu_ingest_manifest','pc2_ingest_compact_batch','pc2_ingest_device_status') and has_function_privilege('anon',p.oid,'EXECUTE')) originals_still_open_expect_9_until_enforce,
 (select count(*) from mr_legacy_secure.device_owners where active) active_mappings_expect_0_then_1,
 (select count(*) from public.ml_pc2_decision_batches where session_date_text='2026-12-21') pc2_batches_2026_12_21,
 (select count(*) from public.ml_pc2_decision_batches where batch_id in ('b07daf6ed84956526cae0d962f593486a055ff9807e03b7a1c7b538e3eb66641','ca7a0dcb368678b17b09327f77d423e9711eecd41a45b0d7c8466880d9884444','57adbfdde56e7b7d602b7b87ad83077342d253466f600b7e366fb9799bd5ac96')) known_batches_expect_3_after_drain;
rollback;
