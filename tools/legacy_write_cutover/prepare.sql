-- Apply on a database used to validate the authenticated Android and PWA writers.
-- Supply the verified app-account UUID using SET market_radar.verified_writer = '<uuid>'.
-- This file deliberately leaves all existing grants and legacy routes in place.
create schema if not exists market_radar_access;
revoke all on schema market_radar_access from public, anon, authenticated;
create table if not exists market_radar_access.legacy_writers (
    owner_id uuid primary key references auth.users(id) on delete cascade
);
revoke all on table market_radar_access.legacy_writers from public, anon, authenticated;

insert into market_radar_access.legacy_writers(owner_id)
values (current_setting('market_radar.verified_writer')::uuid)
on conflict do nothing;

create or replace function market_radar_access.is_legacy_writer()
returns boolean
language sql stable security definer set search_path = ''
as $$
    select exists (
        select 1 from market_radar_access.legacy_writers
        where owner_id = (select auth.uid())
    )
$$;
revoke all on function market_radar_access.is_legacy_writer() from public, anon, authenticated;
grant usage on schema market_radar_access to authenticated;
grant execute on function market_radar_access.is_legacy_writer() to authenticated;

do $$
declare
    table_name text;
begin
    foreach table_name in array array[
        'app_config', 'trades_v2', 'ml_brain_snapshots', 'ml_option_chain_snapshots',
        'ml_evaluation_outcomes', 'ml_recommendation_outcomes', 'ml_rejected_candidate_outcomes',
        'ml_daily_accuracy', 'ml_pc2_authority_decisions'
    ] loop
        execute format('grant select, insert, update on public.%I to authenticated', table_name);
        execute format('drop policy if exists mr_verified_writer_read on public.%I', table_name);
        execute format('drop policy if exists mr_verified_writer_insert on public.%I', table_name);
        execute format('drop policy if exists mr_verified_writer_update on public.%I', table_name);
        execute format('create policy mr_verified_writer_read on public.%I for select to authenticated using ((select market_radar_access.is_legacy_writer()))', table_name);
        execute format('create policy mr_verified_writer_insert on public.%I for insert to authenticated with check ((select market_radar_access.is_legacy_writer()))', table_name);
        execute format('create policy mr_verified_writer_update on public.%I for update to authenticated using ((select market_radar_access.is_legacy_writer())) with check ((select market_radar_access.is_legacy_writer()))', table_name);
    end loop;
end
$$;
