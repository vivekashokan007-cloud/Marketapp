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
