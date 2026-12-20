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
-- REVIEW DRAFT ONLY. Not in supabase/migrations, not deployed.
-- Never rewrite historical first_seen values: legacy provenance remains NULL.
-- The native POST omits both columns, so its payload shape is unchanged.
-- A manually supplied client clock/marker is overridden, even with table-level INSERT.
alter table public.mr_market_source_captures
    add column first_seen_authority text
    check (first_seen_authority is null or first_seen_authority = 'SERVER_CLOCK_V1');

create function public.mr_capture_stamp_first_seen_v1()
returns trigger language plpgsql security invoker
set search_path = pg_catalog
as $$
begin
    new.first_seen_at := clock_timestamp();
    new.first_seen_authority := 'SERVER_CLOCK_V1';
    return new;
end
$$;
revoke all on function public.mr_capture_stamp_first_seen_v1() from public, anon, authenticated;

-- Existing bytea compatibility trigger runs first by name. Valid and bodyless-error
-- receipt INSERTs receive the same server clock; invalid rows still fail constraints.
create trigger zz_mr_capture_stamp_first_seen_v1
before insert on public.mr_market_source_captures
for each row execute function public.mr_capture_stamp_first_seen_v1();

comment on column public.mr_market_source_captures.first_seen_authority is
'SERVER_CLOCK_V1 is assigned by a BEFORE INSERT guard; NULL denotes historical rows without this proof. Never backfill.';
-- No UPDATE of previous rows and no change to RLS, grants on table, raw bodies or IDs.
-- Any eventual production adoption must be a separate reviewed migration, with
-- a readback of deployed trigger + ACLs and transport validation. Do not drop the
-- guard while continuing to treat SERVER_CLOCK_V1 as trustworthy.
