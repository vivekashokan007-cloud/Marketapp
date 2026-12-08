-- app_config.bnf_artifacts_<session> is the forecast the phone INSTALLS. In production (read-only inspection, 8 Dec 2026) app_config carries one permissive
-- policy "Allow all" (FOR ALL, USING true, WITH CHECK true, role PUBLIC) and anon holds SELECT/INSERT/UPDATE: anyone with the public anon key shipped in
-- the app/PWA could insert or overwrite a bundle. The bundle seal is a plain SHA-256, i.e. integrity against transport damage, NOT authenticity.
--
-- This migration narrows ONLY the bnf_artifacts_ prefix, with RESTRICTIVE policies that are ANDed with whatever permissive policy exists (so it is
-- compatible with the current "Allow all" AND with the unapplied s1a split policies). service_role bypasses RLS and keeps writing; reads are untouched;
-- every other app_config key behaves exactly as before. Idempotent. Rollback: rollback/20261208150000_bnf_artifacts_write_protect_down.sql.
do $$
begin
  if to_regclass('public.app_config') is null then
    raise exception 'BNF_ARTIFACTS_PROTECT_NO_APP_CONFIG';
  end if;
  execute 'drop policy if exists bnf_artifacts_no_client_insert on public.app_config';
  execute 'drop policy if exists bnf_artifacts_no_client_update on public.app_config';
  execute 'drop policy if exists bnf_artifacts_no_client_delete on public.app_config';
  execute $p$create policy bnf_artifacts_no_client_insert on public.app_config as restrictive for insert to anon, authenticated
             with check (key not like 'bnf\_artifacts\_%' escape '\')$p$;
  execute $p$create policy bnf_artifacts_no_client_update on public.app_config as restrictive for update to anon, authenticated
             using (key not like 'bnf\_artifacts\_%' escape '\') with check (key not like 'bnf\_artifacts\_%' escape '\')$p$;
  execute $p$create policy bnf_artifacts_no_client_delete on public.app_config as restrictive for delete to anon, authenticated
             using (key not like 'bnf\_artifacts\_%' escape '\')$p$;
end $$;
