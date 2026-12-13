-- These functions are installed as row triggers. Clients do not call them as RPCs.
-- Remove inherited EXECUTE without modifying lifecycle policies or trigger bodies.
set local lock_timeout = '3s';
revoke execute on function public.bnf_paper_events_order()
    from public, anon, authenticated;
revoke execute on function public.bnf_paper_release_on_close()
    from public, anon, authenticated;

do $$
declare
    trigger_name text;
    trigger_function regprocedure;
begin
    foreach trigger_name in array array['bnf_paper_events_order', 'bnf_paper_release_on_close'] loop
        trigger_function := to_regprocedure(format('public.%I()', trigger_name));
        if has_function_privilege('anon', trigger_function, 'EXECUTE')
           or has_function_privilege('authenticated', trigger_function, 'EXECUTE') then
            raise exception 'Client EXECUTE remains on %', trigger_name;
        end if;
        if not exists (
            select 1 from pg_trigger
            where tgrelid = 'public.bnf_paper_events'::regclass
              and tgname = trigger_name
              and tgfoid = trigger_function
              and tgenabled in ('O', 'A')
        ) then
            raise exception 'Paper lifecycle trigger unavailable for %', trigger_name;
        end if;
    end loop;
    if not has_function_privilege('authenticated', 'public.bnf_admit(text,text,jsonb)', 'EXECUTE')
       or has_function_privilege('anon', 'public.bnf_admit(text,text,jsonb)', 'EXECUTE')
       or not has_table_privilege('authenticated', 'public.bnf_paper_events', 'INSERT') then
        raise exception 'Managed Paper admission or event privileges differ from the expected contract';
    end if;
end
$$;
