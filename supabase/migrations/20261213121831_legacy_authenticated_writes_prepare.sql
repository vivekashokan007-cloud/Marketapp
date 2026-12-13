-- Additive client preparation. Existing anonymous rights are deliberately unchanged until rollout verification.
-- Use the single established account that already owns Paper settings and a cloud checkpoint.
do $$
declare writer uuid; owners integer;
begin
    select count(distinct s.owner_id), min(s.owner_id::text)::uuid into owners, writer
    from public.bnf_paper_settings s join public.mr_cloud_heads h on h.owner_id=s.owner_id;
    if owners <> 1 then raise exception 'Expected exactly one established app owner, found %', owners; end if;
    perform set_config('market_radar.verified_writer', writer::text, true);
end
$$;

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
    sequence_name text;
begin
    foreach table_name in array array[
        'app_config', 'trades_v2', 'ml_brain_snapshots', 'ml_option_chain_snapshots',
        'ml_evaluation_outcomes', 'ml_recommendation_outcomes', 'ml_rejected_candidate_outcomes',
        'ml_daily_accuracy', 'ml_pc2_authority_decisions', 'ml_decisions', 'position_ticks', 'ml_generated_candidates', 'sandbox_orders'
    ] loop
        execute format('grant select, insert on public.%I to authenticated', table_name);
        if table_name not in ('ml_generated_candidates', 'sandbox_orders') then
            execute format('grant update on public.%I to authenticated', table_name);
        end if;
        for sequence_name in select pg_get_serial_sequence(format('public.%I', table_name), a.attname)
            from pg_attribute a where a.attrelid = format('public.%I', table_name)::regclass
            and a.attnum > 0 and not a.attisdropped loop
            if sequence_name is not null then
                execute format('grant usage, select on sequence %s to authenticated', sequence_name);
            end if;
        end loop;
        execute format('drop policy if exists mr_verified_writer_read on public.%I', table_name);
        execute format('drop policy if exists mr_verified_writer_insert on public.%I', table_name);
        execute format('drop policy if exists mr_verified_writer_update on public.%I', table_name);
        execute format('create policy mr_verified_writer_read on public.%I for select to authenticated using ((select market_radar_access.is_legacy_writer()))', table_name);
        execute format('create policy mr_verified_writer_insert on public.%I for insert to authenticated with check ((select market_radar_access.is_legacy_writer()))', table_name);
        if table_name not in ('ml_generated_candidates', 'sandbox_orders') then
            execute format('create policy mr_verified_writer_update on public.%I for update to authenticated using ((select market_radar_access.is_legacy_writer())) with check ((select market_radar_access.is_legacy_writer()))', table_name);
        end if;
    end loop;
end
$$;
