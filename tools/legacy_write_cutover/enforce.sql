-- Run after prepare.sql and after checking the authenticated client and relay paths.
-- App config's restrictive forecast-key policies remain in force.
set local lock_timeout = '3s';

do $$
declare
    table_name text;
begin
    if not exists (select 1 from market_radar_access.legacy_writers) then
        raise exception 'No verified legacy writer is registered';
    end if;
    foreach table_name in array array[
        'app_config', 'trades_v2', 'ml_brain_snapshots', 'ml_option_chain_snapshots',
        'ml_evaluation_outcomes', 'ml_recommendation_outcomes', 'ml_rejected_candidate_outcomes',
        'ml_daily_accuracy', 'ml_pc2_authority_decisions', 'ml_decisions', 'position_ticks', 'ml_generated_candidates', 'sandbox_orders'
    ] loop
        if not exists (
            select 1 from pg_class
            where oid = format('public.%I', table_name)::regclass and relrowsecurity
        ) then
            raise exception 'Expected RLS on %', table_name;
        end if;
        execute format('revoke insert, update, delete on public.%I from public, anon', table_name);
        execute format('drop policy if exists mr_legacy_writer_insert_gate on public.%I', table_name);
        execute format('drop policy if exists mr_legacy_writer_update_gate on public.%I', table_name);
        execute format('drop policy if exists mr_legacy_writer_delete_gate on public.%I', table_name);
        execute format('create policy mr_legacy_writer_insert_gate on public.%I as restrictive for insert to authenticated with check ((select market_radar_access.is_legacy_writer()))', table_name);
        if table_name in ('ml_generated_candidates', 'sandbox_orders') then
            execute format('create policy mr_legacy_writer_update_gate on public.%I as restrictive for update to authenticated using (false)', table_name);
        else
            execute format('create policy mr_legacy_writer_update_gate on public.%I as restrictive for update to authenticated using ((select market_radar_access.is_legacy_writer())) with check ((select market_radar_access.is_legacy_writer()))', table_name);
        end if;
        execute format('create policy mr_legacy_writer_delete_gate on public.%I as restrictive for delete to authenticated using (false)', table_name);
        if has_table_privilege('anon', format('public.%I', table_name), 'INSERT,UPDATE,DELETE') then
            raise exception 'Anon retains write privileges on %', table_name;
        end if;
    end loop;
end
$$;
