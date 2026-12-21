-- The migration runner executes this transactionally before guard.sql.
-- Do not wait indefinitely for the live capture table or change any rows.
set local lock_timeout = '2s';
set local statement_timeout = '30s';
lock table public.mr_market_source_captures in access exclusive mode;
do $$
begin
    if not (select relrowsecurity from pg_class where oid='public.mr_market_source_captures'::regclass)
       or not has_table_privilege('authenticated','public.mr_market_source_captures','INSERT')
       or has_any_column_privilege('authenticated','public.mr_market_source_captures','UPDATE')
       or has_table_privilege('authenticated','public.mr_market_source_captures','DELETE')
       or has_table_privilege('anon','public.mr_market_source_captures','INSERT')
       or has_any_column_privilege('anon','public.mr_market_source_captures','UPDATE')
       or (select count(*) from pg_trigger where tgrelid='public.mr_market_source_captures'::regclass and not tgisinternal) <> 1
       or not exists(select 1 from pg_trigger where tgrelid='public.mr_market_source_captures'::regclass
                     and tgname='mr_capture_normalize_legacy_hex_v1' and tgenabled='O' and not tgisinternal)
       or not exists(select 1 from information_schema.columns where table_schema='public'
                     and table_name='mr_market_source_captures' and column_name='first_seen_at'
                     and column_default='clock_timestamp()' and is_nullable='NO')
       or exists(select 1 from information_schema.columns where table_schema='public'
                 and table_name='mr_market_source_captures' and column_name='first_seen_authority')
       or to_regprocedure('public.mr_capture_stamp_first_seen_v1()') is not null then
       raise exception 'CAPTURE_CLOCK_PRODUCTION_PRECONDITION_FAILED';
    end if;
end
$$;
